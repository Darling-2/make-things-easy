#!/usr/bin/env python3
"""swarm 复用第十批：Orca approve/deny/reply 回推命令面核实与接线。

核实结论（stablyai/orca @1766ecb，2026-12-22，文档 + CLI 源码）：
  · `orchestration approve|deny --dispatch <id> --prompt <approvalId>
    --reason <text>` 存在，三旗必填；deny 恒可用，approve 须用户在
    Orca 设置开启 coordinator 批准（先答者胜）。
  · escalation 携带 approval payload（approvalId/allowedActions/
    personOnly）；personOnly 时 Orca 拒 agent 的 allow。
  · question 回复走 `orchestration send --for <messageId>`。
钉住的语义：回推开关默认关（裁决不调 Orca）；开时 allow→approve、
deny→deny、question→send --for；失败/unsupported 只留痕不改裁决；
personOnly 的 allow 不试；缺 id 不猜；driver notice 捕获回推字段。
全程临时目录 + 假 Orca CLI（真 Orca 未联调）。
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

from agent_stack.agents.drivers.base import RunRequest       # noqa: E402
from agent_stack.agents.drivers.orca import OrcaDriver       # noqa: E402
from agent_stack.flow import decision_gate as DG             # noqa: E402

_ok = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if not cond:
        raise AssertionError(f"{name} {detail}".strip())
    _ok += 1


FAKE_ORCA = r'''
import json, os, sys
log = os.environ["FAKE_ORCA_LOG"]
args = sys.argv[1:]
with open(log, "a", encoding="utf-8") as fh:
    fh.write(json.dumps(args) + "\n")
if os.environ.get("FAKE_ORCA_FAIL"):
    print("error: approval_not_found: gone", file=sys.stderr)
    sys.exit(3)
if args[:1] == ["status"]:
    print(json.dumps({"ok": True, "result": {"app": {"running": True}}}))
elif args[:2] == ["orchestration", "run-create"]:
    print(json.dumps({"ok": True, "result": {"runId": "run_1"}}))
elif args[:2] == ["orchestration", "task-create"]:
    print(json.dumps({"ok": True, "result": {"taskId": "task_1"}}))
elif args[:2] == ["orchestration", "worker-start"]:
    print(json.dumps({"ok": True, "result": {"dispatchId": "disp_1"}}))
elif args[:2] == ["orchestration", "check"]:
    state = os.environ["FAKE_ORCA_LOG"] + ".checks"
    n = int(open(state).read()) if os.path.exists(state) else 0
    open(state, "w").write(str(n + 1))
    if n == 0:
        msgs = [{"type": "escalation", "subject": "Allow rm?",
                 "body": "worker wants rm", "taskId": "task_1",
                 "dispatchId": "disp_1", "id": "msg_9",
                 "payload": {"v": 1, "approvalId": "appr_1",
                             "allowedActions": ["allow", "deny"],
                             "personOnly": True}}]
    else:
        msgs = [{"type": "worker_done", "subject": "done", "body": "ok",
                 "taskId": "task_1", "dispatchId": "disp_1",
                 "outcome": "succeeded", "filesModified": []}]
    print(json.dumps({"ok": True, "result": {"messages": msgs}}))
else:
    print(json.dumps({"ok": True, "result": {}}))
'''


def _fake(tmp: Path) -> tuple[list[str], Path]:
    script = tmp / "fake_orca.py"
    script.write_text(FAKE_ORCA, encoding="utf-8")
    log = tmp / "calls.jsonl"
    os.environ["FAKE_ORCA_LOG"] = str(log)
    os.environ.pop("FAKE_ORCA_FAIL", None)
    return [sys.executable, str(script)], log


def _calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [json.loads(x) for x in log.read_text(
        encoding="utf-8").splitlines() if x.strip()]


def _esc_gate(life: Path, **notice_kw) -> str:
    notice = {"type": "escalation", "subject": "Allow rm?",
              "body": "worker wants rm", "task_id": "task_1",
              "dispatch_id": "disp_1", "approval_id": "appr_1",
              "allowed_actions": ["allow", "deny"],
              "person_only": False, "message_id": "msg_9",
              **notice_kw}
    out = DG.gate_from_orca_notice(notice, topic="t1", unit_id="root",
                                   life=life)
    assert out["ok"], out
    return out["gate"]["gate_id"]


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        life = tmp / "life"; life.mkdir()
        cmd, log = _fake(tmp)

        # external 上下文落账 + 旧行兼容（无 external 字段读为空 dict）
        gid = _esc_gate(life)
        gate = DG.get_gate(gid, life=life)
        check("external 落账", gate["external"]["approval_id"] == "appr_1"
              and gate["external"]["source"] == "orca", str(gate))
        check("旧行兼容", DG.DecisionGate.from_dict(
            {"gate_id": "g", "question": "q", "options": []}
        ).external == {})

        # 开关默认关：裁决不调 Orca、无收据
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AGENT_STACK_ORCA_APPROVE_PUSHBACK", None)
            out = DG.resolve_gate(gid, "allow", life=life,
                                  orca_command=cmd)
        check("默认关不回推", out["ok"] and "orca_pushback" not in out
              and _calls(log) == [], str(out))

        # 开关开：allow → approve 三旗齐
        gid = _esc_gate(life, approval_id="appr_2", subject="Allow ls?")
        with patch.dict(os.environ,
                        {"AGENT_STACK_ORCA_APPROVE_PUSHBACK": "1"}):
            out = DG.resolve_gate(gid, "allow", note="已核范围",
                                  life=life, orca_command=cmd)
        calls = _calls(log)
        check("allow 回推 approve", out["orca_pushback"]["status"]
              == "pushed" and calls[-1][:2]
              == ["orchestration", "approve"]
              and "--dispatch" in calls[-1]
              and "disp_1" in calls[-1] and "--prompt" in calls[-1]
              and "appr_2" in calls[-1] and "--reason" in calls[-1]
              and "已核范围" in calls[-1], str(calls))
        check("收据落账", DG.get_gate(gid, life=life)["external"]
              ["pushback"]["status"] == "pushed")

        # deny → deny
        gid = _esc_gate(life, approval_id="appr_3", subject="Allow mv?")
        with patch.dict(os.environ,
                        {"AGENT_STACK_ORCA_APPROVE_PUSHBACK": "on"}):
            out = DG.resolve_gate(gid, "deny", life=life,
                                  orca_command=cmd)
        check("deny 回推 deny", _calls(log)[-1][:2]
              == ["orchestration", "deny"]
              and out["orca_pushback"]["status"] == "pushed")

        # 回推失败只留痕，不改裁决
        gid = _esc_gate(life, approval_id="appr_4", subject="Allow cp?")
        os.environ["FAKE_ORCA_FAIL"] = "1"
        with patch.dict(os.environ,
                        {"AGENT_STACK_ORCA_APPROVE_PUSHBACK": "1"}):
            out = DG.resolve_gate(gid, "allow", life=life,
                                  orca_command=cmd)
        os.environ.pop("FAKE_ORCA_FAIL", None)
        gate = DG.get_gate(gid, life=life)
        check("失败不改裁决", out["ok"] and gate["status"] == "resolved"
              and gate["resolution"]["option"] == "allow"
              and out["orca_pushback"]["status"] == "failed"
              and "rc=3" in out["orca_pushback"]["detail"], str(out))

        # personOnly 的 allow 不试（unsupported、无新调用）；deny 仍推
        gid = _esc_gate(life, approval_id="appr_5", subject="Allow dd?",
                        person_only=True)
        before = len(_calls(log))
        with patch.dict(os.environ,
                        {"AGENT_STACK_ORCA_APPROVE_PUSHBACK": "1"}):
            out = DG.resolve_gate(gid, "allow", life=life,
                                  orca_command=cmd)
        check("personOnly allow 不试",
              out["orca_pushback"]["status"] == "unsupported"
              and "personOnly" in out["orca_pushback"]["detail"]
              and len(_calls(log)) == before, str(out))

        # 缺 approval_id：unsupported 不猜
        gid = _esc_gate(life, approval_id="", subject="Allow tar?")
        with patch.dict(os.environ,
                        {"AGENT_STACK_ORCA_APPROVE_PUSHBACK": "1"}):
            out = DG.resolve_gate(gid, "deny", life=life,
                                  orca_command=cmd)
        check("缺 id unsupported",
              out["orca_pushback"]["status"] == "unsupported"
              and len(_calls(log)) == before, str(out))

        # question → send --for <message_id>
        out = DG.gate_from_orca_notice(
            {"type": "question", "subject": "Which file?",
             "body": "a or b", "task_id": "task_1",
             "dispatch_id": "disp_1", "message_id": "msg_42"},
            topic="t1", unit_id="root", life=life)
        gid = out["gate"]["gate_id"]
        with patch.dict(os.environ,
                        {"AGENT_STACK_ORCA_APPROVE_PUSHBACK": "1"}):
            out = DG.resolve_gate(gid, "provided", note="用 a",
                                  life=life, orca_command=cmd)
        calls = _calls(log)
        check("question 回推 send --for",
              calls[-1][:2] == ["orchestration", "send"]
              and "--for" in calls[-1] and "msg_42" in calls[-1]
              and "用 a" in calls[-1]
              and out["orca_pushback"]["status"] == "pushed",
              str(calls[-1]))

        # 非 Orca gate：开关开也不推
        out = DG.create_gate("本地问题？", options=["yes", "no"],
                             topic="t1", life=life)
        gid = out["gate"]["gate_id"]
        before = len(_calls(log))
        with patch.dict(os.environ,
                        {"AGENT_STACK_ORCA_APPROVE_PUSHBACK": "1"}):
            out = DG.resolve_gate(gid, "yes", life=life,
                                  orca_command=cmd)
        check("非 Orca gate 不推", "orca_pushback" not in out
              and len(_calls(log)) == before)

        # driver notice 捕获 approval payload 字段
        cmd2, _log2 = _fake(tmp)
        driver = OrcaDriver("orca", {"command": cmd2, "poll_s": 0.05,
                                     "agent": "codex",
                                     "decision_gate": False})
        result = driver.run(RunRequest(
            role="executor", prompt="do it", cwd=str(tmp), timeout=30,
            topic="t1", key="root:root:e0:executor"))
        notices = result.meta.get("notices") or []
        check("driver 捕获 approval 字段", result.rc == 0
              and notices and notices[0]["approval_id"] == "appr_1"
              and notices[0]["allowed_actions"] == ["allow", "deny"]
              and notices[0]["person_only"] is True
              and notices[0]["message_id"] == "msg_9",
              str(result.meta))

    print(f"全部通过（{_ok} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
