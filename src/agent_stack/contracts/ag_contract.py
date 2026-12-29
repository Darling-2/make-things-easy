"""AG 契约层（B1/T1）：三角单元之间的两层契约——schema、fail-closed 校验、compat 纯函数。

依据：b1-taskbook-20261117.md §3 T1（签名钉死，实现不得偏离）与《递归三角
单元系统·审查修订版》§B5/B6/B7。本模块是纯契约：零 IO、零模型调用、
零生产消费者（B1 只落形状与规则，B2 才接线 flow/blackboard 与 arbiter）。

两层（B6）：
  · 结构层 InterfaceSpec / ArtifactSpec / CheckSpec / SkeletonSpec——
    compat() 判「provider 的保证 ⊇ consumer 的期望」。
  · 承诺层 AGContract——谁向谁承诺哪个接口、状态机、证据哈希（B5）。

为什么处处 fail-closed：契约是并行单元之间唯一的话。两边对同一接口的
理解不一致时，宽松解析（any 放行 / 未知字段忽略 / 缺键补默认）不会报错，
只会让两个单元各自按自己的理解烧完模型额度，到运行期才发现对不上。所以：
类型词汇封闭、未知类型一律不相容、形状缺键多键一律违规、ref 解析不到
一律违规——所有分歧在提交契约的那一刻就摆到人面前。

类型词汇（B6 封闭集）：string|integer|number|boolean|null|array<T>|object|
enum[...]|union[...]|ref:<name>。禁 any——any 等于把「参数是什么」退回没说。

实现注记（任务书留白处的钉死，供评审与 B2 对齐）：
1. AGContract.key：任务书字段清单没列 key，但 B5「provider_id/consumer_id/
   interface_name 与 contract_key 三元组一致」必须有一份可对比的 key 快照才
   成立（T2 commit_contract 校验 payload["key"] 也是这么对的）。故在本类末尾
   加 `key: dict = {}`；空 = 未携带（旧数据），非空则必须与三元组全等。
2. ref:<name> 的解析域：字段清单里没有全局类型注册表，ref 只在**本侧 spec
   内**解析——先查 data_schema.properties[name].type，再查同名参数的 type；
   解析不到即违规（不可解析 ref → 不相容，B6）。
3. assumes / guarantees 是条目列表：str = 散文假设（不参与结构比较），dict =
   结构化规格条目，按形状分派给 interface/artifact/check 校验。compat(a, g)
   的 a 取 consumer 契约的 assumes、g 取 provider 契约的 guarantees；接口
   条目按 name 配对、产物条目按 path 配对；provider 多保证的条目不违规
   （consumer 拿到超集不受影响），consumer 依赖的每一条 provider 必须等价
   保证——这才是 fail-closed 的面。
4. ARTIFACT_FORMATS 是封闭词表：「格式约束不可比 → 不相容」（B6）要求
   format 可判定。扩词表 = 改契约，contracts/** 在冻结区里走人工评审，
   不是运行时宽容。
5. 与 base.from_dict 的分工：**读取**宽容（未知字段忽略，历史文件不炸），
   **提交**严格（validate_spec 拒掉一切形状漂移）——宽容只给读者，不给写者。
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field

from .base import Contract

DEFAULT_MAX_DEPTH = 12          # B6：ref 展开深度上限（compat 参数可调）
_PARSE_DEPTH_MAX = 64           # 类型串嵌套上限（array<array<…>> 层数）；
                                # 超限按 malformed 处理，不让校验闸吃 RecursionError（T3 D2）
ARTIFACT_KINDS = ("doc", "research", "config", "data")
ARTIFACT_FORMATS = ("markdown", "json", "yaml", "text", "csv", "binary")
SKELETON_SCOPES = ("internal", "cross-unit")
CONTRACT_STATUSES = ("proposed", "committed", "superseded")
ATOMIC_TYPES = frozenset(("string", "integer", "number", "boolean", "null", "object"))
EXPECT_KEYS = frozenset(("exit", "stdout_regex", "stderr_regex"))
NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

INTERFACE_KEYS = frozenset(("name", "params", "returns", "data_schema"))
ARTIFACT_KEYS = frozenset(("path", "kind", "format", "encoding", "max_bytes",
                           "schema_version", "required_fields", "file_types"))
#: Windows 盘符绝对路径（`C:/x` / `C:\x`）。校验 artifact.path 时必须和
#: POSIX 的 `/` 同等对待：否则在 Windows 上 `C:/Users/...` 会被当成相对路径放行。
_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")
CHECK_KEYS = frozenset(("id", "argv", "expect", "timeout_s"))
CONTRACT_KEYS = frozenset(("proposal_owner_id", "provider_id", "consumer_id",
                           "interface_name", "version", "layer", "key",
                           "assumes", "guarantees", "checks", "status",
                           "supersedes", "changed_fields", "producer_model",
                           "evidence_sha256"))
SKELETON_KEYS = frozenset(("version", "artifacts"))
SKELETON_ART_KEYS = frozenset(("id", "producer", "kind", "depends_on",
                               "write_set", "satisfies", "scope"))


# ── canonical 序列化与 key（B5）─────────────────────────────────────────

def _nfc(obj):
    """递归 NFC 归一所有 str（键与值）。哈希之前先归一：等价形式必须等价，
    否则「同一个 payload 两种写法」会算出两个 evidence/key-dir，幂等与
    篡改检测就全部失效。"""
    if isinstance(obj, str):
        return unicodedata.normalize("NFC", obj)
    if isinstance(obj, dict):
        return {(unicodedata.normalize("NFC", k) if isinstance(k, str) else k): _nfc(v)
                for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_nfc(v) for v in obj]
    return obj


def canonical_json(obj) -> str:
    """确定性 JSON：键排序、紧凑分隔符、非 ASCII 不转义、str 一律 NFC。

    evidence_sha256 与 key_dir_name 都从它算——两个「内容相同」的 payload
    必须得到同一个串。非 JSON 类型（set/datetime/自造对象）让它炸
    （TypeError）：契约数据必须可落盘；静默替它转串等于让证据哈希绑在
    一个没人复算过的形状上。
    """
    return json.dumps(_nfc(obj), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def sha256_hex(text: str) -> str:
    """原文 sha256（不归一——归一是 canonical_json 的职责，分层才可推理）。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def contract_key(provider_id, consumer_id, interface_name) -> dict:
    """B5 身份三元组。键名固定，canonical_json 再排序一次（双保险）。"""
    return {"provider_id": provider_id, "consumer_id": consumer_id,
            "interface_name": interface_name}


def key_display(key: dict) -> str:
    """仅人读（日志/面板）。可能含用户可控字符，禁止当文件名/目录名用。"""
    return ":".join(str(key.get(k, "")) for k in
                    ("provider_id", "consumer_id", "interface_name"))


def key_dir_name(key: dict) -> str:
    """key 的目录名：sha256(canonical_json(key 三元组))[:24]（12 字节 hex，B5）。

    只认三元组本身：payload 上的附加元数据键不影响目录名；缺三元组字段
    按空串参与哈希——那就是另一个 key（fail-closed 不补默认）。"""
    triple = contract_key(key.get("provider_id", ""),
                          key.get("consumer_id", ""),
                          key.get("interface_name", ""))
    return sha256_hex(canonical_json(triple))[:24]


# ── 类型词汇（B6 封闭集）───────────────────────────────────────────────

def _split_top(s: str) -> list[str]:
    """按顶层逗号切分（忽略 <>[]{} 嵌套内的逗号：array<int,int> 不被切开）。"""
    parts: list[str] = []
    depth = 0
    cur: list[str] = []
    for ch in s:
        if ch in "<[{(":
            depth += 1
        elif ch in ">]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur).strip())
    return parts


_COMPOUND_UNMATCHED = object()


def _parse_array_type(s: str, depth: int):
    """解析 array<...> 臂；前缀不匹配时返回 _COMPOUND_UNMATCHED 让调用方继续。"""
    if s.startswith("array<") and s.endswith(">"):
        inner = parse_type(s[6:-1], depth + 1)
        return ("array", inner) if inner is not None else None
    return _COMPOUND_UNMATCHED


def _parse_union_type(s: str, depth: int):
    """解析 union[...] 臂；任一成员 malformed 即整体 None。"""
    if s.startswith("union[") and s.endswith("]"):
        inner = s[6:-1]
        if not inner:
            return None
        members = [parse_type(p, depth + 1) for p in _split_top(inner)]
        if any(m is None for m in members):
            return None
        return ("union", members)
    return _COMPOUND_UNMATCHED


def _parse_enum_type(s: str, depth: int):
    """解析 enum[...] 臂；空值成员按 malformed 处理。"""
    if s.startswith("enum[") and s.endswith("]"):
        inner = s[5:-1]
        if not inner:
            return None
        values = [unicodedata.normalize("NFC", v) for v in _split_top(inner)]
        if any(v == "" for v in values):
            return None
        return ("enum", values)
    return _COMPOUND_UNMATCHED


def _parse_ref_type(s: str, depth: int):
    """解析 ref:<name> 臂；name 不合标识符词法按 malformed（None）。"""
    if s.startswith("ref:"):
        name = s[4:]
        return ("ref", name) if NAME_RE.match(name) else None
    return _COMPOUND_UNMATCHED


def parse_type(t, depth: int = 0):
    """类型词汇解析。返回
      ("atomic", 名) | ("array", 内层) | ("union", [成员]) | ("enum", [值])
      | ("ref", 名)
    不认识 / malformed / 嵌套超 _PARSE_DEPTH_MAX → None。fail-closed：调用方
    把 None 判为违规/不相容——类型词汇是封闭集，出现词表外的写法就是两边对
    接口的理解已经分叉。嵌套深度用参数显式传递、不靠解释器栈深兜底：几千层
    array<array<…>> 的类型串在解析层就按 malformed 返回 None（上层转成
    type.unknown 违规串），校验闸不许崩（T3 D2）。
    """
    if not isinstance(t, str):
        return None
    if depth > _PARSE_DEPTH_MAX:
        return None
    s = unicodedata.normalize("NFC", t).strip()
    if not s:
        return None
    if s in ATOMIC_TYPES:
        return ("atomic", s)
    for parse_arm in (_parse_array_type, _parse_union_type,
                      _parse_enum_type, _parse_ref_type):
        result = parse_arm(s, depth)
        if result is not _COMPOUND_UNMATCHED:
            return result
    return None


def _show(t) -> str:
    """把解析后的类型结构还原成可读串（违规串里给人和 arbiter 看）。"""
    kind, val = t
    if kind == "atomic":
        return val
    if kind == "array":
        return f"array<{_show(val)}>"
    if kind == "union":
        return "union[" + ",".join(_show(m) for m in val) + "]"
    if kind == "enum":
        return "enum[" + ",".join(val) + "]"
    return "ref:" + val


# ── 五个 frozen dataclass（字段 = 修订版 §3.1 + B5/B6 修订）─────────────

@dataclass(frozen=True)
class InterfaceSpec(Contract):
    """接口规格（B6 结构层）：params/returns/data_schema 是 compat 的全部输入。

    params 条目形状钉死 {name,type,required}；data_schema 省略合法（接口
    可以不声明数据形状），但一旦声明必须三键齐全（B6）。"""
    name: str = ""
    params: list = field(default_factory=list)     # [{name,type,required}]
    returns: str = "null"
    data_schema: dict = field(default_factory=dict)


@dataclass(frozen=True)
class ArtifactSpec(Contract):
    """产物规格：T2 按 path 相对落盘，绝对路径与 .. 在 validate 就拦
    （OS 级沙箱是 B5 的第二道，这里先挡住建模层面的逃逸）。"""
    path: str = ""                # POSIX 规范化相对路径
    kind: str = "doc"             # doc|research|config|data
    format: str = "markdown"
    encoding: str = "utf-8"
    max_bytes: int = 0            # 0 = 不校验大小
    schema_version: str = "1"
    required_fields: list = field(default_factory=list)
    file_types: list = field(default_factory=list)


@dataclass(frozen=True)
class CheckSpec(Contract):
    """检查规格：argv 数组化（禁字符串命令——shell 拼接是注入面）、
    expect 非空（一条什么都不判的检查等于没检查）、timeout 有界。"""
    id: str = ""
    argv: list = field(default_factory=list)
    expect: dict = field(default_factory=dict)     # 键⊆{exit,stdout_regex,stderr_regex}
    timeout_s: int = 60                            # ∈[1,600]


@dataclass(frozen=True)
class AGContract(Contract):
    """承诺层（B5）：谁向谁承诺哪个接口。key 快照与三元组必须全等。

    proposal_owner_id 取代废弃的 unit 字段（B5）；evidence_sha256 由
    compute_evidence_sha256 对「去掉自身后的 canonical 序列化」计算，
    正文任何一字被改都表现为重算不符。"""
    proposal_owner_id: str = ""
    provider_id: str = ""
    consumer_id: str = ""
    interface_name: str = ""
    version: str = "1"
    layer: str = "interface"
    assumes: list = field(default_factory=list)    # str 散文 / dict 规格条目
    guarantees: list = field(default_factory=list)
    checks: list = field(default_factory=list)     # CheckSpec 条目（dict）
    status: str = "proposed"                       # proposed|committed|superseded
    supersedes: str = ""
    changed_fields: list = field(default_factory=list)
    producer_model: str = ""
    evidence_sha256: str = ""
    # ── 实现注记 1：B5 三元组快照（任务书清单之外的唯一新增字段）──
    key: dict = field(default_factory=dict)


@dataclass(frozen=True)
class SkeletonSpec(Contract):
    """骨架（head planner 产出）：artifacts 条目形状钉死七键（修订版 §3.1）——
    缺键 = 计划没说清谁产什么、归谁读；多键 = 计划文本与骨架已漂移。"""
    version: int = 0
    artifacts: list = field(default_factory=list)


_SPEC_CLASS_SHAPES = {
    InterfaceSpec: "interface",
    ArtifactSpec: "artifact",
    CheckSpec: "check",
    AGContract: "contract",
    SkeletonSpec: "skeleton",
}


# ── 证据哈希（B5）──────────────────────────────────────────────────────

def evidence_payload(x) -> dict:
    """参与证据哈希的载荷：整个 payload 去掉 evidence_sha256 自身。"""
    d = x.to_dict() if isinstance(x, Contract) else dict(x)
    d.pop("evidence_sha256", None)
    return d


def compute_evidence_sha256(x) -> str:
    """证据哈希 = sha256(canonical_json(payload 去掉 evidence_sha256))。

    契约一旦落盘，内容任何一字被篡改都表现为重算不符——T2 的 read_current
    判「v 文件与 intent 一致」靠的就是它。"""
    return sha256_hex(canonical_json(evidence_payload(x)))


# ── 违规串工具 ─────────────────────────────────────────────────────────

def _safe(v) -> str:
    """违规串里的值：一行、可读、截断——violations 会被逐行分类与断言，
    换行会把 B2 arbiter 的分类打碎。"""
    s = v if isinstance(v, str) else repr(v)
    s = s.replace("\n", "\\n").replace("\r", "\\r")
    return s[:120]


def _prefixed(vio: list[str], prefix: str) -> list[str]:
    """嵌套条目的违规串带位次前缀：arbiter 要能定位到哪条假设出的错。"""
    return [f"{prefix}:{v}" for v in vio]


def _unknown_keys(d: dict, known: frozenset, code: str) -> list[str]:
    """形状漂移在提交闸拦下（读取侧 from_dict 仍宽容）：多出来的键意味着
    规格文本与实现开始各说各话，B6 的可比性建立在键集封闭上。"""
    return [f"{code}:{k}" for k in sorted(set(d) - known)]


def _shape(x):
    """形状判定。先精确类名，再按键集猜 dict（契约数据的键集都是封闭的）。"""
    if isinstance(x, Contract):
        return _SPEC_CLASS_SHAPES.get(type(x)) or _shape(x.to_dict())
    if not isinstance(x, dict):
        return None
    if "artifacts" in x:
        return "skeleton"
    if "provider_id" in x or "proposal_owner_id" in x:
        return "contract"
    if "argv" in x or "expect" in x:
        return "check"
    if "params" in x or "returns" in x or "data_schema" in x:
        return "interface"
    if "path" in x or ("kind" in x and "format" in x):
        return "artifact"
    return None


def validate_spec(spec) -> list[str]:
    """fail-closed 全量校验：返回违规串列表（稳定、带原因码），空 = 合法。

    接受五个 spec 的数据类实例或同形 dict（T2 黑板落盘与回读的都是 dict，
    提交闸必须能直接吃 payload）。形状都认不出 → 本身即违规，不猜。"""
    d = spec.to_dict() if isinstance(spec, Contract) else spec
    shape = _shape(d)
    if shape == "interface":
        return _validate_interface(d)
    if shape == "artifact":
        return _validate_artifact(d)
    if shape == "check":
        return _validate_check(d)
    if shape == "contract":
        return _validate_ag_contract(d)
    if shape == "skeleton":
        return _validate_skeleton(d)
    return ["spec.unknown_shape"]


# ── validate_spec 分形状校验 ───────────────────────────────────────────

def _validate_interface(d: dict) -> list[str]:
    out = _unknown_keys(d, INTERFACE_KEYS, "interface.unknown_field")
    name = d.get("name")
    if not isinstance(name, str) or not name.strip():
        out.append("interface.empty_name")
    params = d.get("params", [])
    if not isinstance(params, list):
        out.append("interface.params_not_a_list")
        params = []
    seen: set = set()
    for i, p in enumerate(params):
        if not isinstance(p, dict) or set(p) != {"name", "type", "required"}:
            # 参数形状钉死 {name,type,required}：缺 required = 没说清「一定发
            # 还是可能发」，provider 的 required 约束就无从判起（B6）
            out.append(f"interface.params[{i}].bad_shape")
            continue
        if not isinstance(p["name"], str) or not p["name"].strip():
            out.append(f"interface.params[{i}].bad_name")
            continue
        if not isinstance(p["required"], bool):
            out.append(f"interface.params[{i}].bad_required")
        if parse_type(p["type"]) is None:
            out.append(f"type.unknown:interface.params[{i}]={_safe(p['type'])}")
        nm = unicodedata.normalize("NFC", p["name"])
        if nm in seen:
            out.append(f"interface.params[{i}].duplicate:{nm}")
        seen.add(nm)
    if parse_type(d.get("returns")) is None:
        out.append(f"type.unknown:interface.returns={_safe(d.get('returns'))}")
    out.extend(_validate_data_schema(d.get("data_schema")))
    return out


def _validate_ds_property_entries(props: dict) -> list[str]:
    """校验 data_schema.properties 各字段：键非空、值只含合法 type。"""
    out: list[str] = []
    for f in sorted(props):
        pv = props[f]
        if (not f.strip() or not isinstance(pv, dict)
                or set(pv) != {"type"} or parse_type(pv.get("type")) is None):
            out.append(f"interface.data_schema.properties[{_safe(f)}].bad")
    return out


def _validate_ds_required(req, props) -> list[str]:
    """校验 required 为非空 str 列表且每个字段都在 properties 中。"""
    if (not isinstance(req, list)
            or any(not isinstance(x, str) or not x.strip() for x in req)
            or any(x not in props for x in req)):
        return ["interface.data_schema.required_bad"]
    return []


def _validate_data_schema(ds) -> list[str]:
    """B6：data_schema 的 object 必须含 properties/required/additionalProperties
    三键——缺 additionalProperties 时「consumer 多发字段拦不拦」没有答案，
    缺 required 时「provider 必须产什么」没有答案。空缺（{} / None）合法：
    接口可以不声明数据形状，但声明了就必须完整。"""
    if ds is None or ds == {}:
        return []
    if not isinstance(ds, dict):
        return ["interface.data_schema_not_a_dict"]
    if set(ds) != {"properties", "required", "additionalProperties"}:
        return [f"interface.data_schema.bad_shape:keys={_safe(sorted(map(str, ds)))}"]
    props = ds["properties"]
    if not isinstance(props, dict):
        return ["interface.data_schema.properties_not_a_dict"]
    if any(not isinstance(k, str) for k in props):
        return ["interface.data_schema.property_key_not_str"]
    out = _validate_ds_property_entries(props)
    out.extend(_validate_ds_required(ds["required"], props))
    if not isinstance(ds["additionalProperties"], bool):
        out.append("interface.data_schema.additionalProperties_not_bool")
    return out


def _validate_artifact_path(p, out: list[str]) -> bool:
    if not isinstance(p, str) or not p:
        out.append("artifact.path_empty")
        return True
    segs = p.split("/")
    if "\\" in p:
        out.append(f"artifact.path_backslash:{_safe(p)}")
    elif p.startswith("/") or _DRIVE_RE.match(p):
        # 绝对路径 = 逃出黑板目录树：T2 的 key-dir 下只按相对路径落盘
        out.append(f"artifact.path_absolute:{_safe(p)}")
    elif ".." in segs:
        # .. = 目录穿越：就算不绝对，拼到任何基目录下都可能逃逸
        out.append(f"artifact.path_escape:{_safe(p)}")
    elif any(s in ("", ".") for s in segs):
        # 空段(//) 与 .(./) 与尾斜杠 = 没规范化：同一路径两种写法会让产物
        # 对账、pin 检查把同一文件当成两件东西
        out.append(f"artifact.path_not_normalized:{_safe(p)}")
    return False


def _validate_artifact_enum_fields(d: dict, out: list[str]) -> None:
    if d.get("kind") not in ARTIFACT_KINDS:
        out.append(f"artifact.bad_kind:{_safe(d.get('kind'))}")
    if d.get("format") not in ARTIFACT_FORMATS:
        out.append(f"artifact.bad_format:{_safe(d.get('format'))}")
    enc = d.get("encoding", "utf-8")
    if not isinstance(enc, str) or not enc.strip():
        out.append("artifact.bad_encoding")


def _validate_artifact_scalar_fields(d: dict, out: list[str]) -> None:
    mb = d.get("max_bytes", 0)
    if isinstance(mb, bool) or not isinstance(mb, int) or mb < 0:
        out.append(f"artifact.bad_max_bytes:{_safe(mb)}")
    sv = d.get("schema_version", "1")
    if not isinstance(sv, str) or not sv.strip():
        out.append("artifact.bad_schema_version")


def _validate_artifact_list_fields(d: dict, out: list[str]) -> None:
    rf = d.get("required_fields", [])
    if (not isinstance(rf, list)
            or any(not isinstance(x, str) or not x.strip() for x in rf)
            or len(set(rf)) != len(rf)):
        out.append("artifact.bad_required_fields")
    ft = d.get("file_types", [])
    if (not isinstance(ft, list)
            or any(not isinstance(x, str) or not x.strip() for x in ft)):
        out.append("artifact.bad_file_types")


def _validate_artifact_fields(d: dict, out: list[str]) -> None:
    _validate_artifact_enum_fields(d, out)
    _validate_artifact_scalar_fields(d, out)
    _validate_artifact_list_fields(d, out)


def _validate_artifact(d: dict) -> list[str]:
    out = _unknown_keys(d, ARTIFACT_KEYS, "artifact.unknown_field")
    if _validate_artifact_path(d.get("path"), out):
        return out
    _validate_artifact_fields(d, out)
    return out


def _check_argv_problems(argv) -> list[str]:
    """校验 argv：禁字符串命令、非空列表、每个元素是非空 str。"""
    if isinstance(argv, str):
        # 禁字符串命令：那是 shell 拼接——本仓库对 shell=True 的老教训
        return ["check.argv_string_command"]
    if not isinstance(argv, list) or not argv:
        return ["check.empty_argv"]
    out: list[str] = []
    for i, a in enumerate(argv):
        if not isinstance(a, str) or not a.strip():
            out.append(f"check.argv[{i}].bad_element")
    return out


def _check_expect_entry_problem(k, v) -> str | None:
    """单个 expect 键值校验；返回违规串或 None。"""
    if k not in EXPECT_KEYS:
        return f"check.expect_unknown_key:{_safe(k)}"
    if k == "exit":
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 255:
            return f"check.expect_exit_bad:{_safe(v)}"
        return None
    if not isinstance(v, str) or not v.strip():
        return f"check.expect_regex_bad:{_safe(k)}"
    try:
        re.compile(v)
    except re.error:
        # 正则编不过：这条检查在运行期必然抛异常，提交期就得拦
        return f"check.expect_regex_bad:{_safe(k)}"
    return None


def _check_expect_problems(expect) -> list[str]:
    """校验 expect：必须是非空 dict；逐键校验 exit 范围与正则可编译。"""
    if not isinstance(expect, dict) or not expect:
        # 空 expect = 一条什么都不判的检查：白耗一次执行还假装验证过
        return ["check.empty_expect"]
    out: list[str] = []
    for k in sorted(expect):
        problem = _check_expect_entry_problem(k, expect[k])
        if problem:
            out.append(problem)
    return out


def _validate_check(d: dict) -> list[str]:
    out = _unknown_keys(d, CHECK_KEYS, "check.unknown_field")
    if not isinstance(d.get("id"), str) or not d["id"].strip():
        out.append("check.empty_id")
    out.extend(_check_argv_problems(d.get("argv")))
    out.extend(_check_expect_problems(d.get("expect")))
    ts = d.get("timeout_s")
    if isinstance(ts, bool) or not isinstance(ts, int) or not 1 <= ts <= 600:
        out.append(f"check.timeout_bad:{_safe(ts)}")
    return out


def _contract_key_problems(d: dict) -> list[str]:
    key = d.get("key")
    if "key" not in d or key == {}:
        # 未携带（字段默认 {}）或显式空 dict：无 key 快照，B5 一致性无从
        # 校验，放行；T2 落盘 payload 时才要求携带与三元组全等的 key
        return []
    if not isinstance(key, dict):
        # None/[]/""/0/[dict…]/False：不是「没带 key」，是「带了个坏 key」。
        # 原来的 `if key:` 真值判断把这类假值形状短路成「未携带」静默放行
        # （T3 D1：篡改者把 key 换成任意假值即可绕过 B5 一致性闸），所以
        # fail-closed 按形状判：除缺失与 {} 外的一切非 dict 一律拒
        return ["contract.key_not_a_dict"]
    expect_key = contract_key(d.get("provider_id"), d.get("consumer_id"),
                              d.get("interface_name"))
    if _nfc(key) != _nfc(expect_key):
        # B5：key 快照与三元组不符 = 落盘时 key 与正文来自两次不同的
        # 构造。T2 按 key-dir 寻址，这里不拦就会「文件名说是 A，
        # 内容说是 B」
        return ["contract.key_mismatch"]
    return []


def _contract_entries_problems(d: dict, fname: str) -> list[str]:
    entries = d.get(fname)
    if not isinstance(entries, list):
        return [f"contract.{fname}_not_a_list"]
    out: list[str] = []
    for i, e in enumerate(entries):
        if isinstance(e, str):
            if not e.strip():
                out.append(f"contract.{fname}[{i}].empty_entry")
            continue
        if not isinstance(e, dict):
            out.append(f"contract.{fname}[{i}].bad_entry_type")
            continue
        if "provider_id" in e or "proposal_owner_id" in e:
            # 契约嵌契约：递归校验不收敛，属建模错误，直接拒
            out.append(f"contract.{fname}[{i}].nested_contract")
            continue
        out.extend(_prefixed(validate_spec(e), f"contract.{fname}[{i}]"))
    return out


def _contract_checks_problems(d: dict) -> list[str]:
    checks = d.get("checks")
    if not isinstance(checks, list):
        return ["contract.checks_not_a_list"]
    out: list[str] = []
    for i, c in enumerate(checks):
        if not isinstance(c, dict):
            out.append(f"contract.checks[{i}].bad_entry_type")
            continue
        out.extend(_prefixed(validate_spec(c), f"contract.checks[{i}]"))
    return out


def _contract_evidence_problems(d: dict) -> list[str]:
    ev = d.get("evidence_sha256", "")
    if not isinstance(ev, str):
        return ["contract.evidence_not_a_string"]
    if ev and not SHA256_RE.match(ev):
        return ["contract.evidence_format"]
    if ev and ev != compute_evidence_sha256(d):
        # 证据哈希与正文不符：要么正文被改过，要么哈希算在另一份正文上。
        # 提交期不拦，篡改就要等到 T2 读回来才发现
        return ["contract.evidence_mismatch"]
    return []


def _validate_ag_contract(d: dict) -> list[str]:
    out: list[str] = []
    unknown = sorted(set(d) - CONTRACT_KEYS - {"unit"})
    out.extend(f"contract.unknown_field:{k}" for k in unknown)
    if "unit" in d:
        # B5：unit 字段废弃，署名一律 proposal_owner_id——旧名混进来说明
        # 写入方还在用废弃口径，读方按哪个算都会错
        out.append("contract.deprecated_unit_field:unit")
    for f in ("proposal_owner_id", "provider_id", "consumer_id",
              "interface_name", "version"):
        v = d.get(f)
        if not isinstance(v, str) or not v.strip():
            out.append(f"contract.empty_field:{f}")
    if d.get("layer") != "interface":
        out.append(f"contract.bad_layer:{_safe(d.get('layer'))}")
    if d.get("status") not in CONTRACT_STATUSES:
        out.append(f"contract.bad_status:{_safe(d.get('status'))}")
    out.extend(_contract_key_problems(d))
    for fname in ("assumes", "guarantees"):
        out.extend(_contract_entries_problems(d, fname))
    out.extend(_contract_checks_problems(d))
    if not isinstance(d.get("supersedes", ""), str):
        out.append("contract.bad_supersedes")
    cf = d.get("changed_fields", [])
    if (not isinstance(cf, list)
            or any(not isinstance(x, str) or not x.strip() for x in cf)):
        out.append("contract.bad_changed_fields")
    if not isinstance(d.get("producer_model", ""), str):
        out.append("contract.bad_producer_model")
    out.extend(_contract_evidence_problems(d))
    return out


def _skeleton_id_problem(a: dict, i: int, seen: set) -> None:
    """校验 artifact id：非空 str、同骨架内不重复；重复时不加入 seen。"""
    aid = a["id"]
    if not isinstance(aid, str) or not aid.strip():
        return f"skeleton.artifacts[{i}].bad_id"
    if aid in seen:
        return f"skeleton.artifacts[{i}].duplicate_id:{_safe(aid)}"
    seen.add(aid)
    return None


def _skeleton_list_fields_problem(a: dict, i: int) -> list[str]:
    """校验 depends_on/write_set/satisfies 均为非空 str 列表。"""
    out: list[str] = []
    for lk in ("depends_on", "write_set", "satisfies"):
        lv = a[lk]
        if (not isinstance(lv, list)
                or any(not isinstance(x, str) or not x.strip() for x in lv)):
            out.append(f"skeleton.artifacts[{i}].bad_{lk}")
    return out


def _validate_skeleton_artifact(a, i: int, seen: set, out: list[str]) -> None:
    """校验单个 skeleton artifact 的形状与各字段；坏形状直接跳过其余字段。"""
    if not isinstance(a, dict) or set(a) != SKELETON_ART_KEYS:
        out.append(f"skeleton.artifacts[{i}].bad_shape")
        return
    id_problem = _skeleton_id_problem(a, i, seen)
    if id_problem:
        out.append(id_problem)
    if not isinstance(a["producer"], str) or not a["producer"].strip():
        out.append(f"skeleton.artifacts[{i}].bad_producer")
    if a["kind"] not in ARTIFACT_KINDS:
        out.append(f"skeleton.artifacts[{i}].bad_kind:{_safe(a['kind'])}")
    out.extend(_skeleton_list_fields_problem(a, i))
    if a["scope"] not in SKELETON_SCOPES:
        out.append(f"skeleton.artifacts[{i}].bad_scope:{_safe(a['scope'])}")


def _validate_skeleton(d: dict) -> list[str]:
    out = _unknown_keys(d, SKELETON_KEYS, "skeleton.unknown_field")
    ver = d.get("version")
    if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
        out.append(f"skeleton.bad_version:{_safe(ver)}")
    arts = d.get("artifacts")
    if not isinstance(arts, list) or not arts:
        # 空骨架 = 计划没说要做出任何东西：照它执行等于什么都不交付
        out.append("skeleton.empty_artifacts")
        return out
    seen: set = set()
    for i, a in enumerate(arts):
        _validate_skeleton_artifact(a, i, seen, out)
    return out


# ── compat（B6 结构相容，纯函数零 IO）──────────────────────────────────

def _is_contract_payload(d) -> bool:
    return isinstance(d, dict) and (
        "provider_id" in d or "proposal_owner_id" in d)


def _compat_contract_name_problem(ad: dict, gd: dict) -> str | None:
    ain, gin = ad.get("interface_name"), gd.get("interface_name")
    if (isinstance(ain, str) and isinstance(gin, str)
            and unicodedata.normalize("NFC", ain)
            != unicodedata.normalize("NFC", gin) and ain and gin):
        return (f"contract.interface_name_mismatch:a={_safe(ain)};"
                f"g={_safe(gin)}")
    return None


def _compat_indexed_entries(a_if: dict, a_art: dict, a_bad: int,
                             g_if: dict, g_art: dict, g_bad: int,
                             max_depth: int) -> list[str]:
    out: list[str] = []
    for nm in sorted(a_if):
        ge = g_if.get(nm)
        if ge is None:
            out.append(f"interface.missing_in_provider:{_safe(nm)}")
            if len(a_if) == 1 and len(g_if) == 1:
                # 1:1 名字对不上：给 arbiter 一个更准的原因码
                gnm = next(iter(g_if))
                out.append(f"interface.name_mismatch:a={_safe(nm)};g={_safe(gnm)}")
        else:
            out.extend(_compat_interface(a_if[nm], ge, max_depth))
    for pth in sorted(a_art):
        ge = g_art.get(pth)
        if ge is None:
            out.append(f"artifact.missing_in_provider:{_safe(pth)}")
        else:
            out.extend(_compat_artifact(a_art[pth], ge))
    if a_bad:
        out.append(f"compat.unrecognized_spec:a={a_bad}")
    if g_bad:
        out.append(f"compat.unrecognized_spec:g={g_bad}")
    return out


def compat(a, g, max_depth: int = 12) -> list[str]:
    """结构相容（B6 方向）：provider 的保证 ⊇ consumer 的期望。空 = 相容。

    a = consumer 期望 spec，g = provider 保证 spec；可为 InterfaceSpec /
    ArtifactSpec 数据类实例、同形 dict，或 AGContract（数据类或 dict——
    a 取它的 assumes、g 取它的 guarantees，接口条目按 name 配对、产物条目
    按 path 配对）。违规串稳定、带原因码，供 B2 arbiter 分类。纯函数零 IO。

    规则（B6）：接口 name 相等；provider 必发的参数/字段 ⊆ consumer 保证
    提供的；consumer 可能发而 provider 不认识的 → 拒（除非 provider 显式
    additionalProperties=true）；参数 type(g) ⊇ type(a)；返回 type(g) ⊆
    type(a)；ArtifactSpec path/kind/format 相等 ∧ a.required_fields ⊆
    g.required_fields；checks 不参与结构相容（检查是过程性约定，不是形状）。
    """
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 1:
        raise ValueError(f"max_depth 必须是 ≥1 的 int：{_safe(max_depth)}")
    out: list[str] = []
    ad = a.to_dict() if isinstance(a, Contract) else a
    gd = g.to_dict() if isinstance(g, Contract) else g
    a_con = _is_contract_payload(ad)
    g_con = _is_contract_payload(gd)
    if a_con != g_con:
        # 一边是契约一边是裸 spec：没法判断谁在假设谁在保证——不猜
        return ["compat.kind_mismatch:one_side_is_contract"]
    if a_con and g_con:
        name_problem = _compat_contract_name_problem(ad, gd)
        if name_problem:
            out.append(name_problem)
    a_entries, a_v = _entries_of(ad, "a", a_con)
    g_entries, g_v = _entries_of(gd, "g", g_con)
    out.extend(a_v)
    out.extend(g_v)
    a_if, a_art, a_bad, a_iv = _index_entries(a_entries)
    g_if, g_art, g_bad, g_iv = _index_entries(g_entries)
    out.extend(a_iv)
    out.extend(g_iv)
    out.extend(_compat_indexed_entries(
        a_if, a_art, a_bad, g_if, g_art, g_bad, max_depth))
    return out


def _entries_of(d, side: str, is_contract: bool) -> tuple:
    """归一成条目列表。契约形状的，a 取 assumes、g 取 guarantees。"""
    if not isinstance(d, dict):
        return [], [f"compat.unrecognized_spec:{side}"]
    if not is_contract:
        return [d], []
    label = "consumer" if side == "a" else "provider"
    entries = d.get("assumes" if side == "a" else "guarantees")
    if not isinstance(entries, list):
        return [], [f"compat.{label}_entries_not_a_list"]
    usable = [e for e in entries if isinstance(e, dict)]
    if not usable:
        # 只剩散文假设（str 条目给人看，机器不可比）→ 结构上什么都没承诺
        return [], [f"compat.no_{label}_spec"]
    return usable, []


def _index_entries(entries: list) -> tuple:
    """条目索引：接口按 name、产物按 path；同侧重复 = 自相矛盾，单独报。"""
    ifs: dict = {}
    arts: dict = {}
    bad = 0
    out: list[str] = []
    for e in entries:
        s = _shape(e)
        if s == "interface":
            nm = unicodedata.normalize("NFC", str(e.get("name", "")))
            if nm in ifs:
                out.append(f"compat.duplicate_interface:{_safe(nm)}")
            else:
                ifs[nm] = e
        elif s == "artifact":
            pth = unicodedata.normalize("NFC", str(e.get("path", "")))
            if pth in arts:
                out.append(f"compat.duplicate_artifact:{_safe(pth)}")
            else:
                arts[pth] = e
        else:
            bad += 1
    return ifs, arts, bad, out


def _open_extra(ds) -> bool:
    """data_schema.additionalProperties 是否显式为 true——唯一的多发
    参数/字段逃逸阀（B6）。缺省 = 封闭集。"""
    return isinstance(ds, dict) and ds.get("additionalProperties") is True


def _pmap(ps: list, side: str, out: list[str]) -> dict:
    """参数名 → 条目索引；malformed 与重复在原地报（带侧别与位次）。"""
    m: dict = {}
    for i, p in enumerate(ps):
        if (not isinstance(p, dict) or not isinstance(p.get("name"), str)
                or not p["name"].strip()):
            out.append(f"params.malformed:{side}[{i}]")
            continue
        nm = unicodedata.normalize("NFC", p["name"])
        if nm in m:
            out.append(f"params.duplicate:{nm}")
            continue
        m[nm] = p
    return m


def _type_pair(ta, tg, where: str, a_spec: dict, g_spec: dict,
               max_depth: int) -> list[str]:
    """「a 侧类型可赋值到 g 侧类型」判定。解析不了先报 type.unknown。"""
    pa, pg = parse_type(ta), parse_type(tg)
    if pa is None:
        return [f"type.unknown:a.{where}={_safe(ta)}"]
    if pg is None:
        return [f"type.unknown:g.{where}={_safe(tg)}"]
    return _assignable(pa, pg, a_spec, g_spec, max_depth, where)


def _assignable_union_sub(vs, sup, a_spec, g_spec, max_depth, where,
                          depth, chain_a, chain_g) -> list[str]:
    """union ⊆ X：每个成员都得装进 X（逐成员报，arbiter 要完整分类）。"""
    out: list[str] = []
    for m in vs:
        out.extend(_assignable(m, sup, a_spec, g_spec, max_depth, where,
                               depth, chain_a, chain_g))
    return out


def _assignable_union_sup(sub, vp, a_spec, g_spec, max_depth, where,
                          depth, chain_a, chain_g) -> list[str]:
    """X ⊆ union：装进任一成员即可；全都装不进时按第一支报（输出稳定）。"""
    for m in vp:
        if not _assignable(sub, m, a_spec, g_spec, max_depth, where,
                           depth, chain_a, chain_g):
            return []
    return _assignable(sub, vp[0], a_spec, g_spec, max_depth, where,
                       depth, chain_a, chain_g)


def _assignable_ref_sub(vs, sup, a_spec, g_spec, max_depth, where,
                        depth, chain_a, chain_g) -> list[str]:
    """sub 侧 ref 展开：拒环、拒不可解析，递归到解析出的类型。"""
    if vs in chain_a:
        return [f"ref.cycle:{where}:{vs}"]
    nxt = _resolve_ref(vs, a_spec)
    if nxt is None:
        return [f"ref.unresolvable:{where}:{vs}"]
    return _assignable(nxt, sup, a_spec, g_spec, max_depth, where,
                       depth + 1, chain_a + (vs,), chain_g)


def _assignable_ref_sup(sub, vp, a_spec, g_spec, max_depth, where,
                        depth, chain_a, chain_g) -> list[str]:
    """sup 侧 ref 展开：拒环、拒不可解析，递归到解析出的类型。"""
    if vp in chain_g:
        return [f"ref.cycle:{where}:{vp}"]
    nxt = _resolve_ref(vp, g_spec)
    if nxt is None:
        return [f"ref.unresolvable:{where}:{vp}"]
    return _assignable(sub, nxt, a_spec, g_spec, max_depth, where,
                       depth + 1, chain_a, chain_g + (vp,))


def _assignable_ref(sub, sup, a_spec, g_spec, max_depth, where,
                    depth, chain_a, chain_g) -> list[str]:
    """ref 分支：先判深度上限，再按 sub/sup 哪侧是 ref 展开。"""
    if depth + 1 > max_depth:
        return [f"ref.too_deep:{where}"]
    ks = sub[0]
    if ks == "ref":
        return _assignable_ref_sub(sub[1], sup, a_spec, g_spec, max_depth,
                                   where, depth, chain_a, chain_g)
    return _assignable_ref_sup(sub, sup[1], a_spec, g_spec, max_depth,
                              where, depth, chain_a, chain_g)


def _assignable_simple(sub, sup, a_spec, g_spec, max_depth, where,
                       depth, chain_a, chain_g) -> list[str]:
    """非 union/ref 的结构类型：array 协变、enum 集合包含、integer⊆number。"""
    ks, vs = sub
    kp, vp = sup
    if ks == "array" and kp == "array":
        return _assignable(vs, vp, a_spec, g_spec, max_depth, where,
                           depth, chain_a, chain_g)
    if ks == "enum" and kp == "enum":
        missing = sorted(set(vs) - set(vp))
        if missing:
            return [f"enum.value_missing:{where}={','.join(missing)}"]
        return []
    if (ks == "atomic" and kp == "atomic"
            and vs == "integer" and vp == "number"):
        return []      # 整数集 ⊂ 实数集——B6 唯一的跨类型相容
    return [f"type.not_assignable:{where}:a={_show(sub)};g={_show(sup)}"]


def _assignable(sub, sup, a_spec: dict, g_spec: dict, max_depth: int, where: str,
                depth: int = 0, chain_a: tuple = (), chain_g: tuple = ()) -> list[str]:
    """sub 类型的值能否装进 sup（B6 可赋值规则）。空列表 = 可赋值。

    规则：相等 | integer⊆number（数字按集合包含严格判定，反向即拒）|
    array<T>⊆array<T'> iff T⊆T'（协变）| X⊆union[..X..] | union 逐成员 |
    enum 值集包含（enum 只对 enum——对 string/number「格式约束不可比」→
    不相容）| ref 展开递归（拒环 + 深度上限 max_depth）| 裸 object 仅对
    object。unknown/不可解析/超深一律不相容。"""
    if sub == sup:
        return []
    ks, vs = sub
    kp, vp = sup
    if ks == "union":
        return _assignable_union_sub(vs, sup, a_spec, g_spec, max_depth, where,
                                     depth, chain_a, chain_g)
    if kp == "union":
        return _assignable_union_sup(sub, vp, a_spec, g_spec, max_depth, where,
                                     depth, chain_a, chain_g)
    if ks == "ref" or kp == "ref":
        return _assignable_ref(sub, sup, a_spec, g_spec, max_depth, where,
                               depth, chain_a, chain_g)
    return _assignable_simple(sub, sup, a_spec, g_spec, max_depth, where,
                              depth, chain_a, chain_g)


def _resolve_ref(name: str, spec: dict):
    """ref:<name> 只在本侧 spec 内解析：data_schema.properties 优先，
    其次同名参数的 type（实现注记 2）。指到别家的类型等于引用一个无法
    核对的东西——解析不到按不可解析处理（B6 fail-closed）。"""
    ds = spec.get("data_schema")
    if isinstance(ds, dict):
        props = ds.get("properties")
        if isinstance(props, dict) and name in props:
            pv = props.get(name)
            if isinstance(pv, dict):
                return parse_type(pv.get("type"))
            return None
    for p in (spec.get("params") or []):
        if isinstance(p, dict) and p.get("name") == name:
            return parse_type(p.get("type"))
    return None


def _interface_name_problem(a: dict, g: dict) -> str | None:
    """接口名必须是非空且 NFC 归一后相等；否则返回 name_mismatch 违规串。"""
    an, gn = a.get("name"), g.get("name")
    if isinstance(an, str) and isinstance(gn, str):
        an = unicodedata.normalize("NFC", an)
        gn = unicodedata.normalize("NFC", gn)
    if not isinstance(an, str) or not isinstance(gn, str) or not an or not gn or an != gn:
        # name 相等是可比前提；双方都必须真有名字（空名 = 没说清比的是哪个接口）
        return (f"interface.name_mismatch:a={_safe(a.get('name'))};"
                f"g={_safe(g.get('name'))}")
    return None


def _interface_param_lists(a: dict, g: dict, out: list[str]) -> tuple[list, list]:
    """取双方 params 列表；非 list（含缺失）报 malformed 并归一为空列表。"""
    aps = a.get("params") if isinstance(a.get("params"), list) else None
    gps = g.get("params") if isinstance(g.get("params"), list) else None
    if aps is None or gps is None:
        out.append("params.malformed:not_a_list")
        aps = aps or []
        gps = gps or []
    return aps, gps


def _interface_param_compat(am: dict, gm: dict, g_open: bool,
                            a: dict, g: dict, max_depth: int,
                            out: list[str]) -> None:
    """参数级相容：未知参数、必发未承诺、共有参数类型可赋值。"""
    for nm in sorted(am):
        if nm not in gm and not g_open:
            out.append(f"params.unknown_to_provider:{nm}")
    for nm in sorted(gm):
        if gm[nm].get("required") is not True:
            continue
        ap = am.get(nm)
        if ap is None:
            out.append(f"params.required_unknown_to_consumer:{nm}")
        elif ap.get("required") is not True:
            # provider 要求必发、consumer 只承诺「可能发」：运行期会间歇缺参，
            # 这种 bug 用例测不出来，只能在契约上拦
            out.append(f"params.required_not_promised:{nm}")
    for nm in sorted(set(am) & set(gm)):
        out.extend(_type_pair(am[nm].get("type"), gm[nm].get("type"),
                              f"params.{nm}", a, g, max_depth))


def _compat_interface(a: dict, g: dict, max_depth: int) -> list[str]:
    """接口相容（B6 方向）：provider 接受 ⊇ consumer 发送；
    provider 返回 ⊆ consumer 接受。"""
    out: list[str] = []
    name_problem = _interface_name_problem(a, g)
    if name_problem:
        out.append(name_problem)
    aps, gps = _interface_param_lists(a, g, out)
    am = _pmap(aps, "a", out)
    gm = _pmap(gps, "g", out)
    _interface_param_compat(am, gm, _open_extra(g.get("data_schema")),
                           a, g, max_depth, out)
    # returns：provider 返回 g ⊆ consumer 接受 a（方向与参数相反）
    out.extend(_type_pair(g.get("returns"), a.get("returns"), "returns", a, g, max_depth))
    out.extend(_compat_data_schema(a.get("data_schema"), g.get("data_schema"),
                                   a, g, max_depth))
    return out


def _ds_parts(ds) -> tuple:
    """data_schema 形状拆解（B6 三键）。返回 (properties, required, allow, 违规)；
    任一部件不可靠时对应槽位为 None（调用方跳过字段级比较）。"""
    if not isinstance(ds, dict):
        return None, None, None, ["data_schema.malformed:not_a_dict"]
    if set(ds) != {"properties", "required", "additionalProperties"}:
        return None, None, None, [f"data_schema.malformed:keys={_safe(sorted(map(str, ds)))}"]
    out: list[str] = []
    props = ds["properties"]
    if not isinstance(props, dict):
        return None, None, None, ["data_schema.malformed:properties_not_a_dict"]
    if any(not isinstance(k, str) for k in props):
        return None, None, None, ["data_schema.malformed:property_key_not_str"]
    for f in sorted(props):
        pv = props[f]
        if (not f.strip() or not isinstance(pv, dict)
                or set(pv) != {"type"} or parse_type(pv.get("type")) is None):
            out.append(f"data_schema.malformed:property:{_safe(f)}")
            props = None
            break
    req = ds["required"]
    if (not isinstance(req, list)
            or any(not isinstance(x, str) or not x.strip() for x in req)):
        out.append("data_schema.malformed:required_not_strlist")
        req = None
    allow = ds["additionalProperties"]
    if not isinstance(allow, bool):
        out.append("data_schema.malformed:additionalProperties_not_bool")
        allow = None
    return props, req, allow, out


def _compat_data_schema(ads, gds, a_spec: dict, g_spec: dict,
                        max_depth: int) -> list[str]:
    """data_schema（consumer 发送的数据形状）：g.required ⊆ a 保证提供；
    a 可能发的字段 g 不认识 → 拒（除非 g additionalProperties=true，B6）；
    共有字段按「provider 接受 ⊇ consumer 发送」判型。"""
    out: list[str] = []
    a_has = isinstance(ads, dict) and bool(ads)
    g_has = isinstance(gds, dict) and bool(gds)
    if a_has and not g_has:
        # provider 没声明数据形状：consumer 要发结构化数据就无从核对 → 拦
        out.append("data_schema.missing_in_provider")
        return out
    if g_has and not a_has:
        # provider 声明了形状但没要求必发字段：consumer 不发结构化数据不构成
        # 冲突；一旦 g.required 非空而 consumer 连形状都没声明 → 拦
        _, gr_, _, gbad = _ds_parts(gds)
        out.extend(gbad)
        if gr_:
            out.append("data_schema.missing_in_consumer")
        return out
    if not a_has:
        return out
    ap_, ar_, aa_, abad = _ds_parts(ads)
    gp_, gr_, ga_, gbad = _ds_parts(gds)
    out.extend(abad)
    out.extend(gbad)
    if None in (ap_, ar_, aa_, gp_, gr_, ga_):
        return out
    for f in sorted(gr_):
        if f not in ap_:
            out.append(f"data_schema.required_unknown_to_consumer:{f}")
        elif f not in ar_:
            out.append(f"data_schema.required_not_promised:{f}")
    for f in sorted(ap_):
        if f not in gp_ and not ga_:
            out.append(f"data_schema.unknown_to_provider:{f}")
    for f in sorted(set(ap_) & set(gp_)):
        out.extend(_type_pair(ap_[f].get("type"), gp_[f].get("type"),
                              f"data_schema.{f}", a_spec, g_spec, max_depth))
    return out


def _compat_artifact(a: dict, g: dict) -> list[str]:
    """产物相容（B6）：path/kind/format 相等 ∧ a.required_fields ⊆
    g.required_fields。provider 多保证的产物不算违规（consumer 拿到超集
    不受影响）；consumer 依赖的每件产物 provider 必须等价保证。"""
    out: list[str] = []
    ap, gp = a.get("path"), g.get("path")
    if (not isinstance(ap, str) or not isinstance(gp, str) or not ap
            or unicodedata.normalize("NFC", ap)
            != unicodedata.normalize("NFC", gp)):
        out.append(f"artifact.path_mismatch:a={_safe(ap)};g={_safe(gp)}")
        ap = "?"
    if a.get("kind") != g.get("kind"):
        out.append(f"artifact.kind_mismatch:{ap}:a={_safe(a.get('kind'))};"
                   f"g={_safe(g.get('kind'))}")
    if a.get("format") != g.get("format"):
        out.append(f"artifact.format_mismatch:{ap}:a={_safe(a.get('format'))};"
                   f"g={_safe(g.get('format'))}")
    arf, grf = a.get("required_fields"), g.get("required_fields")
    if not isinstance(arf, list) or not isinstance(grf, list):
        out.append(f"artifact.required_fields_malformed:{ap}")
        return out
    missing = sorted({str(x) for x in arf} - {str(x) for x in grf})
    for f in missing:
        out.append(f"artifact.required_field_missing:{ap}:{f}")
    return out


# ── 兄弟接口契约变更请求（ContractCR）────────────────────────────────
CR_DIFF_KEYS = frozenset(("set", "remove", "contract", "note"))


def contract_version_number(version) -> int:
    """把版本号归一成正整数（'1' / 1 / 'v2' 都接受；非法返回 0）。"""
    if isinstance(version, bool):
        return 0
    raw = str(version if version is not None else "").strip().lower()
    if raw.startswith("v"):
        raw = raw[1:]
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _cr_identity_problems(cr: dict) -> list[str]:
    """校验三个身份字段非空 str 且 reason 非空。"""
    bad: list[str] = []
    for key in ("provider_id", "consumer_id", "interface_name"):
        value = cr.get(key)
        if not isinstance(value, str) or not value.strip():
            bad.append(f"contract_cr 缺 {key}")
    if not isinstance(cr.get("reason"), str) or not cr["reason"].strip():
        bad.append("contract_cr 缺 reason（为什么需要改接口）")
    return bad


def _cr_diff_problems(diff) -> list[str]:
    """校验 diff 是非空对象，键封闭，set/contract 为对象。"""
    if not isinstance(diff, dict) or not diff:
        return ["contract_cr 缺非空 diff"]
    bad: list[str] = []
    unknown = sorted(set(diff) - CR_DIFF_KEYS)
    if unknown:
        bad.append(f"contract_cr diff 含未知键：{unknown}")
    if "set" in diff and not isinstance(diff["set"], dict):
        bad.append("contract_cr diff.set 必须是对象")
    if "contract" in diff and not isinstance(diff["contract"], dict):
        bad.append("contract_cr diff.contract 必须是对象")
    return bad


def _cr_affected_problems(affected) -> list[str]:
    """affected_units 允许缺省（None）；给出时必须是非空 str 列表。"""
    if affected is not None and (
            not isinstance(affected, list)
            or any(not isinstance(x, str) or not x.strip() for x in affected)):
        return ["contract_cr affected_units 必须是字符串列表"]
    return []


def validate_contract_cr(cr: dict) -> list[str]:
    """校验子 Unit 提交的 ContractCR（diff + 理由）结构；fail-closed。"""
    if not isinstance(cr, dict):
        return ["contract_cr 必须是对象"]
    bad = _cr_identity_problems(cr)
    bad.extend(_cr_diff_problems(cr.get("diff")))
    base = contract_version_number(cr.get("base_version", 1))
    if base <= 0:
        bad.append("contract_cr base_version 必须是正整数")
    bad.extend(_cr_affected_problems(cr.get("affected_units")))
    return bad


def apply_contract_cr(contract: dict, cr: dict) -> dict:
    """把 ContractCR 的 diff 应用到契约并递增版本号（纯函数）。"""
    out = dict(contract or {})
    diff = cr.get("diff") if isinstance(cr, dict) else {}
    diff = diff if isinstance(diff, dict) else {}
    if isinstance(diff.get("contract"), dict):
        out.update(diff["contract"])
    if isinstance(diff.get("set"), dict):
        out.update(diff["set"])
    for key in diff.get("remove") or []:
        out.pop(str(key), None)
    out["provider_id"] = str(cr.get("provider_id") or out.get("provider_id") or "")
    out["consumer_id"] = str(cr.get("consumer_id") or out.get("consumer_id") or "")
    out["interface_name"] = str(cr.get("interface_name") or out.get("interface_name") or "")
    out["key"] = contract_key(out["provider_id"], out["consumer_id"],
                              out["interface_name"])
    base = contract_version_number(out.get("version", 1)) or 1
    out["version"] = str(base + 1)
    if "evidence_sha256" in out:
        out["evidence_sha256"] = compute_evidence_sha256(out)
    return out


def _contract_identity_problems(base: dict, updated: dict) -> list[str]:
    bad: list[str] = []
    for key in ("provider_id", "consumer_id", "interface_name"):
        old, new = str(base.get(key) or ""), str(updated.get(key) or "")
        if not new:
            bad.append(f"contract.missing_{key}")
        elif old and old != new:
            bad.append(f"contract.identity_changed:{key}:{old}->{new}")
    return bad


def _contract_version_problem(base: dict, updated: dict) -> str | None:
    old_v = contract_version_number(base.get("version", 1)) or 1
    new_v = contract_version_number(updated.get("version", 1)) or 0
    if new_v <= old_v:
        return f"contract.version_not_incremented:{old_v}->{new_v}"
    return None


def _contract_spec_problems(updated: dict) -> list[str]:
    bad: list[str] = []
    for key in ("interface", "artifact", "check", "spec"):
        spec = updated.get(key)
        if isinstance(spec, dict):
            bad.extend(_prefixed(validate_spec(spec), f"contract.{key}"))
    return bad


def _contract_compat_problems(base: dict, updated: dict) -> list[str]:
    bad: list[str] = []
    base_if = base.get("interface") if isinstance(
        base.get("interface"), dict) else None
    new_if = updated.get("interface") if isinstance(
        updated.get("interface"), dict) else None
    if base_if is not None and new_if is not None:
        bad.extend(_prefixed(
            compat(base_if, new_if), "contract.interface_incompatible"))
    if ("assumes" in updated or "guarantees" in updated) and (
            "assumes" in base or "guarantees" in base):
        bad.extend(_prefixed(compat(base, updated), "contract.incompatible"))
    return bad


def _contract_fields_problems(base: dict, updated: dict) -> list[str]:
    old_fields = base.get("fields")
    new_fields = updated.get("fields")
    if new_fields is None:
        return []
    if not isinstance(new_fields, list) or any(
            not isinstance(x, str) or not x.strip() for x in new_fields):
        return ["contract.fields_invalid"]
    if not isinstance(old_fields, list):
        return []
    missing = sorted({str(x) for x in old_fields}
                      - {str(x) for x in new_fields})
    if missing:
        return [f"contract.fields_removed:{missing}"]
    return []


def validate_contract_update(base: dict, updated: dict) -> list[str]:
    """ContractCR 升版前的确定性相容性门禁；空 = 允许自动升版。

    规则：
      1. 身份三元组（provider/consumer/interface_name）不可变更；
      2. 版本号必须严格递增；
      3. 若带结构化 spec（interface/artifact/check）必须过 validate_spec；
      4. 若新旧均含 interface/spec，按 compat(base, updated) 验证向后相容；
      5. 若带 assumes/guarantees，按 AGContract 方向做 compat(base, updated)；
      6. fields 若为列表，必须是字符串且不得删除旧必填字段（只允许新增/保留）。
    """
    if not isinstance(base, dict) or not isinstance(updated, dict):
        return ["contract.shape_invalid"]
    bad = _contract_identity_problems(base, updated)
    version_problem = _contract_version_problem(base, updated)
    if version_problem:
        bad.append(version_problem)
    bad.extend(_contract_spec_problems(updated))
    bad.extend(_contract_compat_problems(base, updated))
    bad.extend(_contract_fields_problems(base, updated))
    return bad


__all__ = [
    "DEFAULT_MAX_DEPTH", "ARTIFACT_KINDS", "ARTIFACT_FORMATS",
    "SKELETON_SCOPES", "CONTRACT_STATUSES",
    "canonical_json", "sha256_hex", "contract_key", "key_display",
    "key_dir_name", "parse_type", "evidence_payload", "compute_evidence_sha256",
    "InterfaceSpec", "ArtifactSpec", "CheckSpec", "AGContract", "SkeletonSpec",
    "validate_spec", "compat", "validate_contract_cr", "apply_contract_cr",
    "contract_version_number", "validate_contract_update",
]
