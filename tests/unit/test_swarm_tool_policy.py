#!/usr/bin/env python3
"""swarm 复用第十七批：工具审批声明式策略配置面。

钉住的语义：
  · config/tool-approval.json 不存在 = 无策略，动词分类行为不变；
  · 配置优先于动词分类：角色规则 > 全局规则 > default > 动词，
    同列表首条命中，allow 放行写工具 / ask 拦只读 / deny 直接拒；
  · 模式 fnmatch 大小写不敏感，全名与 MCP 短名都可命中；
  · 坏配置（坏 JSON/动作/模式/未知字段/角色重名）当场 PolicyError，
    审批路径 fail-closed 不执行，绝不降级为无配置；
  · 改配置按 mtime+size 缓存失效，下一次调用即生效；
  · policy_source 进 outcome 与 decision gate 账本 external。
真配置文件（临时目录）+ 真 gate 账本，不测替身。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import tool_approval as TA            # noqa: E402
from agent_stack.flow import decision_gate as DG              # noqa: E402

_ok = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"{name} {detail}".strip())
    _ok += 1


def _write(tmp: Path, data, name: str = "tool-approval.json") -> Path:
    p = tmp / name
    p.write_text(data if isinstance(data, str)
                 else json.dumps(data, ensure_ascii=False),
                 encoding="utf-8")
    return p


def _env(path: Path):
    return patch.dict(os.environ, {TA.CONFIG_ENV: str(path)})


# ── 无配置 = 行为不变 ────────────────────────────────────────────────

def test_no_config(tmp: Path) -> None:
    missing = tmp / "nope.json"
    check("文件不存在 load 返回 None", TA.load_policy(missing) is None)
    with _env(missing):
        check("无配置写工具仍 ask",
              TA.classify_tool("write_file").action == TA.ASK
              and TA.classify_tool("write_file").source == "verb")
        check("无配置只读仍 allow",
              TA.classify_tool("read_file").action == TA.ALLOW)
        out = TA.request_approval("read_file")
        check("无配置只读结论 read-only",
              out.allowed and out.decision == "read-only"
              and out.source == "verb", str(out))
    check("显式 policy=None 纯动词",
          TA.classify_tool("write_file", policy=None).action == TA.ASK)
    empty = TA.parse_policy({})
    check("空配置 {} 落回动词",
          TA.classify_tool("write_file", policy=empty).source == "verb")


# ── 优先级与模式 ─────────────────────────────────────────────────────

def test_precedence() -> None:
    pol = TA.parse_policy({
        "rules": [
            {"pattern": "mcp__github__get_*", "action": "allow"},
            {"pattern": "write_*", "action": "allow"},
            {"pattern": "read_file", "action": "ask"},
            {"pattern": "*delete*", "action": "deny"},
            {"pattern": "*", "action": "ask"},
        ],
        "roles": {
            "explorer": [{"pattern": "*", "action": "deny"}],
            "executor": {"rules": [
                {"pattern": "read_file", "action": "allow"}]},
        },
    })
    r = TA.classify_tool("write_file", policy=pol)
    check("配置 allow 覆盖动词 ask（写工具放行）",
          r.action == TA.ALLOW and not r.needs_approval
          and r.category == TA.WRITE and r.source == "config:global",
          str(r))
    r = TA.classify_tool("read_file", policy=pol)
    check("配置 ask 覆盖动词 allow（只读也审批）",
          r.action == TA.ASK and r.needs_approval, str(r))
    r = TA.classify_tool("mcp__github__get_issue", policy=pol)
    check("全名模式命中 MCP 工具", r.action == TA.ALLOW, str(r))
    r = TA.classify_tool("mcp__github__delete_issue", policy=pol)
    check("短名模式命中且 deny", r.action == TA.DENY, str(r))
    r = TA.classify_tool("WRITE_FILE", policy=pol)
    check("模式大小写不敏感", r.action == TA.ALLOW, str(r))
    r = TA.classify_tool("write_file", role="Explorer", policy=pol)
    check("角色规则覆盖全局（explorer 全 deny）",
          r.action == TA.DENY and r.source == "config:role:explorer",
          str(r))
    r = TA.classify_tool("read_file", role="executor", policy=pol)
    check("角色覆盖全局 ask→allow",
          r.action == TA.ALLOW
          and r.source == "config:role:executor", str(r))
    r = TA.classify_tool("write_file", role="nobody", policy=pol)
    check("未知角色只看全局", r.action == TA.ALLOW, str(r))
    r = TA.classify_tool("frobnicate", policy=pol)
    check("全局 * 兜底 ask", r.action == TA.ASK
          and r.source == "config:global", str(r))

    first = TA.parse_policy({"rules": [
        {"pattern": "write_*", "action": "deny"},
        {"pattern": "write_file", "action": "allow"}]})
    check("同列表首条命中胜",
          TA.classify_tool("write_file", policy=first).action == TA.DENY)
    dflt = TA.parse_policy({"default": "deny", "rules": [
        {"pattern": "read_*", "action": "allow"}]})
    r = TA.classify_tool("get_status", policy=dflt)
    check("default 覆盖动词 allow→deny",
          r.action == TA.DENY and r.source == "config:default", str(r))
    check("规则命中优先于 default",
          TA.classify_tool("read_file", policy=dflt).action == TA.ALLOW)


# ── request_approval 三处置 ──────────────────────────────────────────

def test_request_outcomes(tmp: Path) -> None:
    cfg = _write(tmp, {"rules": [
        {"pattern": "write_file", "action": "allow"},
        {"pattern": "run_command", "action": "deny"},
        {"pattern": "read_file", "action": "ask"}]})
    calls: list[dict] = []
    old_sink = TA.APPROVAL_SINK
    TA.APPROVAL_SINK = lambda req: (calls.append(req),
                                    {"decision": "allow",
                                     "gate_id": "g1"})[1]
    try:
        with _env(cfg):
            out = TA.request_approval("write_file", {"path": "a"})
            check("policy-allow 不进 gate",
                  out.allowed and out.decision == "policy-allow"
                  and out.source == "config:global" and not calls,
                  str(out))
            out = TA.request_approval("run_command",
                                      {"command": "ls"})
            check("policy-deny 不进 gate 直接拒",
                  not out.allowed and out.decision == "policy-deny"
                  and not calls, str(out))
            out = TA.request_approval("read_file", {"path": "a"},
                                      context={"role": "executor"})
            check("policy-ask 进 gate 且带 policy_source",
                  out.allowed and out.decision == "allow"
                  and len(calls) == 1
                  and calls[0]["policy_source"] == "config:global",
                  str(out))
            check("outcome dict 带 source",
                  out.to_dict()["source"] == "config:global")
    finally:
        TA.APPROVAL_SINK = old_sink


# ── 坏配置当场报错 ───────────────────────────────────────────────────

def test_bad_config(tmp: Path) -> None:
    bads = [
        ("坏 JSON", "{not json"),
        ("顶层非对象", [1, 2]),
        ("未知顶层字段", {"rulez": []}),
        ("rules 非列表", {"rules": {"pattern": "x"}}),
        ("条目非对象", {"rules": ["write_file"]}),
        ("条目未知字段", {"rules": [
            {"pattern": "x", "action": "allow", "actoin": "deny"}]}),
        ("pattern 空", {"rules": [{"pattern": "", "action": "allow"}]}),
        ("pattern 带空白", {"rules": [
            {"pattern": "write file", "action": "allow"}]}),
        ("action 非法", {"rules": [
            {"pattern": "x", "action": "maybe"}]}),
        ("action 缺失", {"rules": [{"pattern": "x"}]}),
        ("roles 非对象", {"roles": []}),
        ("角色未知字段", {"roles": {"a": {"rulez": []}}}),
        ("角色大小写重名", {"roles": {"Explorer": [], "explorer": []}}),
        ("default 非法", {"default": "sometimes"}),
    ]
    for i, (name, data) in enumerate(bads):
        p = _write(tmp, data, name=f"bad{i}.json")
        try:
            TA.load_policy(p)
        except TA.PolicyError:
            check(f"坏配置当场报错：{name}", True)
        else:
            check(f"坏配置当场报错：{name}", False, "未抛 PolicyError")
    # 审批路径：坏配置 fail-closed，不执行、不进 gate
    p = _write(tmp, {"rules": [{"pattern": "x", "action": "maybe"}]},
               name="bad-live.json")
    with _env(p):
        out = TA.request_approval("read_file")
        check("坏配置审批 fail-closed",
              not out.allowed and out.decision == "error"
              and "策略配置非法" in out.detail, str(out))
        try:
            TA.classify_tool("read_file")
        except TA.PolicyError:
            check("classify 坏配置抛 PolicyError", True)
        else:
            check("classify 坏配置抛 PolicyError", False)


# ── 缓存失效与样例 ───────────────────────────────────────────────────

def test_cache_and_example(tmp: Path) -> None:
    p = _write(tmp, {"rules": [
        {"pattern": "write_file", "action": "deny"}]})
    with _env(p):
        check("首读 deny",
              TA.classify_tool("write_file").action == TA.DENY)
        _write(tmp, {"rules": [
            {"pattern": "write_file", "action": "allow"},
            {"pattern": "read_file", "action": "ask"}]})
        check("改配置下一次调用即生效（缓存按 stat 失效）",
              TA.classify_tool("write_file").action == TA.ALLOW)
    example = ROOT / "config" / "tool-approval.example.json"
    pol = TA.load_policy(example)
    check("样例配置可解析", pol is not None and len(pol.rules) == 5)
    check("样例 explorer 全 deny",
          TA.classify_tool("read_file", role="explorer",
                           policy=pol).action == TA.DENY)
    check("仓库无真配置（默认行为不变）",
          not (ROOT / "config" / "tool-approval.json").exists())


# ── gate 账本带 policy_source ────────────────────────────────────────

def test_gate_ledger_source(tmp: Path) -> None:
    life = tmp / "life"
    out = DG.gate_for_tool_approval(
        {"tool": "read_file", "category": "read",
         "reason": "配置策略 config:global 判定 ask",
         "arguments_summary": "path=a", "topic": "t1",
         "unit_id": "u1", "key": "t1:u1:1", "role": "executor",
         "policy_source": "config:global",
         "dedupe_key": "tool-approval:test-policy"},
        life=life, wait_s=0)
    check("ask 建 gate（timeout 结论）", out["decision"] == "timeout",
          str(out))
    gates = DG.list_gates(life=life)["items"]
    check("gate external 带 policy_source",
          len(gates) == 1
          and gates[0]["external"]["policy_source"] == "config:global",
          str(gates))


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_no_config(tmp)
        test_precedence()
        test_request_outcomes(tmp)
        test_bad_config(tmp)
        test_cache_and_example(tmp)
        test_gate_ledger_source(tmp)
    print(f"全部通过（{_ok} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
