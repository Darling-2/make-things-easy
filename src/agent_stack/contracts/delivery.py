"""结构化交付包与派工信封（B2/U3 —— 设计附录 D4/D6 schema 逐字）。

地位与边界
----------
D4 DeliveryEnvelope：单元（Workstream 或子 Topic）交付时写的结构化交付包，
落盘 ``blackboard/deliveries/<unit_id>.json``——落盘由 flow/blackboard.py 的
write_delivery 承担；本模块只管**形状与 fail-closed 校验**，零 IO。

D6 DispatchRecord：派工信封（单元的输入侧账本），落盘
``blackboard/dispatches/<unit_id>-<dispatch_id>.json``，explorer / executor
两种派发各一份。

写者从严、读者宽容：from_dict 忽略未知字段、缺字段用默认值（contracts/base.py
纪律）；validate_envelope / validate_dispatch 是**写前的 fail-closed 闸门**，
返回稳定违规码列表（空列表 = 通过），blackboard 写 API 在落盘前调用，
违规一律拒写。

summary 四节格式约定（D4）
--------------------------
summary 是 markdown，必含四个**二级标题**节。判定规则：存在一行（行首允
许至多空白）以 ``##`` + 空白开头的标题行——即 ATX 二级标题，``###`` 三级
不算——且该行含对应节词即认。四词为「结论」「变更」「验证」「限制」，
逐项检查，缺任一项记违规码 ``summary.missing_section.<节词>``。推荐写法::

    ## 结论
    ## 变更
    ## 验证
    ## 限制
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .base import Contract

__all__ = [
    "DeliveryEnvelope",
    "DispatchRecord",
    "FILE_ROLES",
    "DISPATCH_ROLES",
    "SUMMARY_SECTIONS",
    "validate_envelope",
    "validate_dispatch",
]

#: files[].role 词表（D4）。
FILE_ROLES = ("code", "doc", "data", "config")
#: DispatchRecord.role / permissions 词表（D6）。permissions 是 scope 矩阵键。
DISPATCH_ROLES = ("explorer", "executor")
#: summary 必含的四节标题词（D4）。
SUMMARY_SECTIONS = ("结论", "变更", "验证", "限制")

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_H2_RE = re.compile(r"^##\s")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True)
class DeliveryEnvelope(Contract):
    """D4 结构化交付包（字段=设计附录逐字）。单元级新层，不替代 topic 级
    delivery_gate/deliverables；消费方：verify（sha 复验）、pact checks、
    assembler（读 envelope 优先于散读文件）、micro-fix 闸（D5）。"""

    unit_id: str = ""
    unit_kind: str = ""            # workstream | topic
    summary: str = ""              # 结构化交付报告（markdown，必含四节：结论/变更/验证/限制）
    files: list = field(default_factory=list)      # [{path, sha256, bytes, role: code|doc|data|config}]
    artifacts: list = field(default_factory=list)  # [{artifact_id(对齐骨架), path, sha256, kind}]
    evidence: list = field(default_factory=list)   # [{cmd, rc, duration_s, output_sha256}]  verify 实跑记录
    digest_ref: str = ""           # 单元 digest 引用（blackboard 相对路径）
    tests: list = field(default_factory=list)      # 本单元新增/更新的验收命令
    notes: list = field(default_factory=list)      # 已知限制/未完成项（诚实交付，不许空话）
    produced_at: str = ""
    model: str = ""


@dataclass(frozen=True)
class DispatchRecord(Contract):
    """D6 派工信封（字段=设计附录逐字）。两种派发（explorer/executor）各
    一份；由控制面在 planner 派发时写，任何单元不得改自己的派工信封。"""

    dispatch_id: str = ""          # 幂等键
    unit_id: str = ""
    role: str = ""                 # explorer | executor
    root_goal: str = ""            # 主目标逐字（D7）
    chain_digest_refs: list = field(default_factory=list)   # 根→本单元分支链 digest 引用（D7）
    contract_pins: dict = field(default_factory=dict)
    skeleton_version: int = 0
    write_set: list = field(default_factory=list)
    materials: list = field(default_factory=list)  # 注入材料引用（digest/manifest 条目）
    permissions: str = ""          # explorer|executor（scope 矩阵键）
    created_seq: int = 0


def _as_dict(obj: Any) -> dict | None:
    """宽容入口：dict 直用；Contract/数据类经 to_dict 归一；其余 None。"""
    if isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        d = to_dict()
        return d if isinstance(d, dict) else None
    return None


def _h2_lines(summary: Any) -> list[str]:
    """summary 里的全部二级标题行（ATX ``## `` 开头；``###`` 三级不算）。"""
    if not isinstance(summary, str):
        return []
    out = []
    for ln in summary.splitlines():
        s = ln.strip()
        if _H2_RE.match(s):
            out.append(s)
    return out


def _check_file_entry(f: Any, idx: int) -> list[str]:
    """files[i] 的 fail-closed 检查。违规码不带下标——同一违规在多文件
    重复出现就重复出现，码本身保持稳定可断言。"""
    bad: list[str] = []
    tag = f"files[{idx}]."
    if not isinstance(f, dict):
        return [tag + "not_dict"]
    # 路径：POSIX 相对（禁绝对路径、禁反斜杠、禁 ..、禁缺省）。
    path = f.get("path")
    if not isinstance(path, str) or not path.strip():
        bad.append(tag + "path.missing")
    else:
        if path.startswith("/") or path.startswith("\\") or _DRIVE_RE.match(path):
            bad.append(tag + "path.absolute")
        if "\\" in path:
            bad.append(tag + "path.backslash")
        if ".." in path:
            bad.append(tag + "path.parent_ref")
    # sha256：必填且为 64 位小写 hex（写入时由 blackboard.write_delivery
    # 程序重算比对——这里只管形状，"不许自报"的比对在落盘闸）。
    sha = f.get("sha256")
    if not isinstance(sha, str) or not sha.strip():
        bad.append(tag + "sha256.missing")
    elif not _SHA256_RE.match(sha):
        bad.append(tag + "sha256.not_hex")
    # role 词表。
    if f.get("role") not in FILE_ROLES:
        bad.append(tag + "role.invalid")
    return bad


def _summary_section_problems(summary) -> list[str]:
    """summary 必须包含全部规定的二级标题节。"""
    h2 = _h2_lines(summary)
    bad: list[str] = []
    for word in SUMMARY_SECTIONS:
        if not any(word in h for h in h2):
            bad.append(f"summary.missing_section.{word}")
    return bad


def _files_problems(files) -> list[str]:
    """files 必须是 list；逐条走 _check_file_entry。"""
    if not isinstance(files, list):
        return ["files.not_list"]
    bad: list[str] = []
    for i, f in enumerate(files):
        bad.extend(_check_file_entry(f, i))
    return bad


def _artifacts_problems(artifacts) -> list[str]:
    """artifacts 必须是 list；每项是 dict 且 artifact_id 非空。"""
    if not isinstance(artifacts, list):
        return ["artifacts.not_list"]
    bad: list[str] = []
    for a in artifacts:
        if not isinstance(a, dict):
            bad.append("artifacts[].not_dict")
        elif (not isinstance(a.get("artifact_id"), str)
              or not a["artifact_id"].strip()):
            bad.append("artifacts[].artifact_id.empty")
    return bad


def _evidence_problems(evidence) -> list[str]:
    """evidence 必须是 list；每项 cmd 非空且显式带 rc 键（rc=0 合法）。"""
    if not isinstance(evidence, list):
        return ["evidence.not_list"]
    bad: list[str] = []
    for e in evidence:
        if not isinstance(e, dict):
            bad.append("evidence[].not_dict")
            continue
        cmd = e.get("cmd")
        if not isinstance(cmd, str) or not cmd.strip():
            bad.append("evidence[].cmd.missing")
        if "rc" not in e:
            bad.append("evidence[].rc.missing")
    return bad


def validate_envelope(env: Any) -> list[str]:
    """D4 fail-closed 校验（纯函数、零 IO）：返回稳定违规码列表（空 = 通过）。

    规则（任务书钉死的之外，同类形状违规按同风格补齐，方向一律 fail-closed）：
      envelope.not_dict                  env 不是 dict / 无 to_dict
      unit_id.empty                      unit_id 缺失/空/非字符串
      summary.missing_section.<节词>     缺「结论/变更/验证/限制」任一二级标题
      files.not_list / files[i].not_dict
      files[i].path.missing / .absolute / .backslash / .parent_ref
      files[i].sha256.missing / .not_hex（须 64 位小写 hex）
      files[i].role.invalid（∉ code|doc|data|config）
      artifacts.not_list / artifacts[i].not_dict / artifacts[i].artifact_id.empty
      evidence.not_list / evidence[i].not_dict
      evidence[i].cmd.missing / evidence[i].rc.missing（键级检查——rc=0 是合法值）
      tests.not_list / notes.not_list
    不校验：unit_kind/digest_ref/produced_at/model 取值、bytes 数值——
    任务书未钉，收紧留给 round2 消费方（verify/pact）按需加。
    """
    d = _as_dict(env)
    if d is None:
        return ["envelope.not_dict"]
    bad: list[str] = []

    uid = d.get("unit_id")
    if not isinstance(uid, str) or not uid.strip():
        bad.append("unit_id.empty")

    bad.extend(_summary_section_problems(d.get("summary")))
    bad.extend(_files_problems(d.get("files")))
    bad.extend(_artifacts_problems(d.get("artifacts")))
    bad.extend(_evidence_problems(d.get("evidence")))

    if not isinstance(d.get("tests"), list):
        bad.append("tests.not_list")
    if not isinstance(d.get("notes"), list):
        bad.append("notes.not_list")
    return bad


def validate_dispatch(rec: Any) -> list[str]:
    """D6 fail-closed 校验（纯函数、零 IO）：返回稳定违规码列表（空 = 通过）。

      dispatch.not_dict                 rec 不是 dict / 无 to_dict
      dispatch_id.empty                 幂等键缺失/空/非字符串
      unit_id.empty
      role.invalid                      role ∉ {explorer, executor}
      permissions.invalid               permissions ∉ {explorer, executor}
      write_set.not_list
      write_set.empty_for_executor      executor 的 write_set 必须非空
                                        （写集闸是 executor 的存在意义）；
                                        explorer 允许空——只读探索
    """
    d = _as_dict(rec)
    if d is None:
        return ["dispatch.not_dict"]
    bad: list[str] = []
    if not isinstance(d.get("dispatch_id"), str) or not d["dispatch_id"].strip():
        bad.append("dispatch_id.empty")
    if not isinstance(d.get("unit_id"), str) or not d["unit_id"].strip():
        bad.append("unit_id.empty")
    if d.get("role") not in DISPATCH_ROLES:
        bad.append("role.invalid")
    if d.get("permissions") not in DISPATCH_ROLES:
        bad.append("permissions.invalid")
    ws = d.get("write_set")
    if not isinstance(ws, list):
        bad.append("write_set.not_list")
    elif d.get("role") == "executor" and not ws:
        bad.append("write_set.empty_for_executor")
    return bad
