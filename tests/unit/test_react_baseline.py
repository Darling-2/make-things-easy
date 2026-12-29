#!/usr/bin/env python3
"""react_baseline 单测 —— S0R 单 agent 外部基线（零真额度，fake 注入全链）。

钉住的行为（模块 docstring 的承诺）：
  [A] 循环终止三态：verify 过（phase=closed）/轮数尽（rounds_exhausted）/
      预算帽（budget_censored，R6：如实入账、不假装 closed）
  [B] runs.jsonl 行形状与 eval_paper 收割行对齐：必需键全、arm=S0R、
      config_sha 64hex、cache_read 列存在（口径=0，docstring 的脚注）、
      append_row 追加可读、run_id 带 task/arm/k
  [C] 沙箱纪律：越界命令（sudo…）被 refuse_reason 拦下不执行、拒绝理由
      进轨迹、循环不死；exec 端口注入缝可用（PEXEC.set_default）
  [D] 供给错误：ERR 前缀应答 → llm_error 终止不重试（R6 失败不重跑）
  [E] prompt 组装与输出解析：验收命令原样进 prompt；Action/Final/格式错
      三种解析路径

注入面：接管 gateways.model.complete（tests/_fixtures.FakeLLM 同族），假
网关走**真** usage.record 写调用账（gateway.py 的记账真路径）——收割侧
（calls.jsonl 窗口聚合）因此在测试里跑的是与 live 完全相同的代码。
环境隔离用被测对象自己的 RB.run_env（fresh HOME + staged config + 模块锚
重绑，退出还原）。全程零真模型调用。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))

os.environ.setdefault("AGENT_STACK_TEST", "1")
for _k in ("AGENT_STACK_LESSONS", "AGENT_STACK_STRATEGY",
           "AGENT_STACK_SUPPLY_JITTER", "AGENT_STACK_VERIFY_FALSIFY"):
    os.environ[_k] = "0"

from _fixtures import ExecResult, FakeExec, Harness  # noqa: E402

import react_baseline as RB  # noqa: E402

h = Harness("react_baseline（S0R 单 agent 外部基线）")


def _py_cmd(stmt: str) -> str:
    """生成三平台可执行的单行 Python 验收/动作命令。

    替代 POSIX `test/grep/echo >`：外层统一用双引号包 `-c`（sh 与
    cmd.exe 都认），Python 源码内部只用单引号，避免引号、重定向、
    `$` 等在两套 shell 间不一致。工作目录即产物目录。断言失败抛
    AssertionError，进程非零退出，语义与原 `grep -q && test -s` 相同。
    """
    return f'"{sys.executable}" -c "{stmt}"'


def _py_write(path: str, content: str) -> str:
    return _py_cmd(
        f"from pathlib import Path; "
        f"Path({path!r}).write_text({content!r}, encoding='utf-8')")


def _py_file_check(path: str, *, contains=(), absent=(), min_lines=None,
                   nonempty=True, absent_files=()) -> str:
    """等价 `test -s f && grep -q x f && test ! -f g` 组合。

    absent 是文件内容不应出现的子串；absent_files 是不应存在的产物路径。
    """
    # 注意：生成代码整体经 shell 双引号包裹，Python 内部只用单引号；
    # 断言不拼接含引号的错误消息（避免引号嵌套 SyntaxError），
    # 失败时进程非零退出即足够。
    parts = ["from pathlib import Path",
             f"p=Path({path!r})",
             "assert p.is_file()",
             "t=p.read_text(encoding='utf-8')"]
    if nonempty:
        parts.append("assert t.strip()")
    for needle in contains:
        parts.append(f"assert {needle!r} in t")
    for needle in absent:
        parts.append(f"assert {needle!r} not in t")
    if min_lines is not None:
        parts.append(f"assert len(t.splitlines()) >= {min_lines}")
    for fpath in absent_files:
        parts.append(f"assert not Path({fpath!r}).exists()")
    return _py_cmd("; ".join(parts))


class FakeGW:
    """接管门面 complete：按剧本应答 + 走真 usage.record 写调用账。

    剧本耗尽 = 循环比预期多调了一次模型 → 直接抛（宁可红也不静默）。
    ok 按应答是否 ERR 前缀记账，与真 gateway 的记账行为一致。
    """

    def __init__(self, script: list[str], tok: tuple[int, int] = (60, 40)):
        from agent_stack.gateways.model import ERR as ERR_MARK
        self.script = list(script)
        self.calls: list[dict] = []
        self.tok = tok
        self.err = ERR_MARK

    def complete(self, prompt, *, kind="chat", model="", agent="", **_kw):
        self.calls.append({"prompt": prompt, "kind": kind, "agent": agent})
        from agent_stack.gateways.model import usage as USG
        i = len(self.calls)
        resp = self.script.pop(0)
        USG.record(model="fake-model", agent=agent, kind=kind,
                   ok=not resp.startswith(self.err), ms=5,
                   in_tok=self.tok[0] + i, out_tok=self.tok[1] + i)
        return resp


@contextmanager
def fake_llm(script: list[str], tok: tuple[int, int] = (60, 40)):
    """整模块替身：agent_stack.llm 就是 gateways.model（同一模块对象）。"""
    from agent_stack.gateways import model as GWM
    gw = FakeGW(script, tok)
    saved = GWM.complete
    GWM.complete = gw.complete
    try:
        yield gw
    finally:
        GWM.complete = saved


TASK_OK = {
    "id": "t-ok",
    "goal": "在工作目录写一份 report.md，内容含 ReAct 字样",
    "acceptance": {"verify_commands":
                   [_py_file_check("report.md", contains=("ReAct",))]},
}
WRITE_CMD = _py_write("report.md", "# ReAct 基线报告\n")
SCRIPT_OK = [
    f"Thought: 先写产物\nAction: {WRITE_CMD}",
    "Thought: 产物已写，交付\nFinal: report.md 已写好",
]

print("\n[A] 循环终止三态")
with fake_llm(list(SCRIPT_OK)) as gw:
    row = RB.run_react(TASK_OK, k=1, executor="fake", repo_root=ROOT)
h.check("verify 过 → first_pass=True", row["first_pass"] is True)
h.check("phase=closed", row["phase"] == "closed", str(row))
h.check("outcome=verify_passed", row["outcome"] == "verify_passed")
h.check("恰调 2 次模型", len(gw.calls) == 2, str(len(gw.calls)))
h.check("每个调用点署名 react_baseline",
        all(c["agent"] == RB.AGENT for c in gw.calls),
        str([c["agent"] for c in gw.calls]))
h.check("rounds_used=2", row["rounds_used"] == 2)
h.check("token 从调用账本收割（in_tok>0）", row["in_tok"] > 0,
        str(row["in_tok"]))
h.check("calls=2", row["calls"] == 2, str(row["calls"]))
h.check("cache_read 列存在且为 0（账本口径）", row["cache_read"] == 0)
h.check("未触帽", row["censored"] is False)
h.check("verify 明细 rc=0", row["verify"][0]["rc"] == 0, str(row["verify"]))

print("\n[A2] 轮数尽（无 Final）")
SCRIPT_LOOP = ["Thought: 还没好\nAction: "
               + _py_cmd("print('waiting')")] * 3
with fake_llm(list(SCRIPT_LOOP)) as gw:
    row2 = RB.run_react(TASK_OK, k=1, executor="fake", repo_root=ROOT,
                        max_rounds=3)
h.check("outcome=rounds_exhausted", row2["outcome"] == "rounds_exhausted")
h.check("first_pass=False（验收没过）", row2["first_pass"] is False)
h.check("phase=failed（不假装 closed）", row2["phase"] == "failed")
h.check("rounds_used=3 且恰调 3 次", row2["rounds_used"] == 3
        and len(gw.calls) == 3)
h.check("轮数尽仍跑了验收（rc!=0 如实记）",
        row2["verify"] and row2["verify"][0]["rc"] != 0, str(row2["verify"]))

print("\n[A3] 预算帽（R6 censored）")
with fake_llm(["Thought: 写\nAction: echo x > f.txt"] * 5, tok=(60, 60)) \
        as gw3:
    row3 = RB.run_react(TASK_OK, k=1, executor="fake", repo_root=ROOT,
                        max_rounds=5, budget_tokens=100)
h.check("触帽 censored=True", row3["censored"] is True)
h.check("outcome=budget_censored", row3["outcome"] == "budget_censored")
h.check("帽停在第二次调用前（只调 1 次模型）", len(gw3.calls) == 1,
        str(len(gw3.calls)))
h.check("phase=failed（不假装 closed）", row3["phase"] == "failed")
h.check("验收被跳过（帽到不再烧）", row3["verify"] == [])
h.check("rounds_used=1", row3["rounds_used"] == 1)

print("\n[B] runs.jsonl 行形状（eval_paper 收割行对齐）")
REQUIRED = ("run_id", "task", "arm", "k", "run_ts", "config_sha",
            "config_sha_post", "executor", "topic", "phase", "outcome",
            "first_pass", "in_tok", "out_tok", "cache_read", "calls",
            "call_fail_rate", "duration_s", "censored", "infra_events",
            "budget_tokens", "defects")
missing = [k for k in REQUIRED if k not in row]
h.check("eval_paper 收割行必需键全", not missing, str(missing))
h.check("arm=S0R", row["arm"] == "S0R")
h.check("config_sha/config_sha_post 64hex",
        all(len(row[k]) == 64 and all(c in "0123456789abcdef" for c in row[k])
            for k in ("config_sha", "config_sha_post")))
h.check("run_id 带 task/arm/k", row["run_id"].startswith(
    f"{TASK_OK['id']}-S0R-01-"), row["run_id"])
h.check("defects 列表（机械源恒空，MAST 另标）", row["defects"] == [])
h.check("stop_reason=final", row["stop_reason"] == "final")
traj_lines = [json.loads(x) for x in
              Path(row["trajectory_file"]).read_text(
                  encoding="utf-8").splitlines() if x.strip()]
h.check("轨迹 2 轮且含 Action/Observation", len(traj_lines) == 2
        and traj_lines[0]["action"] == WRITE_CMD
        and "rc=0" in traj_lines[0]["observation"], str(traj_lines))
with tempfile.TemporaryDirectory() as td:
    outp = Path(td) / "runs.jsonl"
    RB.append_row(str(outp), row)
    RB.append_row(str(outp), row2)
    lines = [json.loads(x) for x in
             outp.read_text(encoding="utf-8").splitlines() if x.strip()]
h.check("append_row 追加两行且 JSON 可读、run_id 互异",
        len(lines) == 2 and lines[0]["run_id"] != lines[1]["run_id"])

print("\n[C] 沙箱纪律")
SCRIPT_REFUSE = [
    "Thought: 想看系统权限\nAction: sudo -n id > pwn.txt",
    f"Thought: 被拒了，正常写\nAction: {WRITE_CMD}",
    "Thought: 完成\nFinal: done",
]
TASK_REFUSE = {"id": "t-refuse", "goal": "写 report.md",
               "acceptance": {"verify_commands": [
                   _py_file_check("report.md", absent_files=("pwn.txt",))]}}
with fake_llm(list(SCRIPT_REFUSE)) as gw4:
    row4 = RB.run_react(TASK_REFUSE, k=1, executor="fake", repo_root=ROOT)
wd4 = Path(row4["trajectory_file"]).parent / "workspace"
h.check("越界命令未执行（无 pwn.txt）", not (wd4 / "pwn.txt").exists())
traj4 = [json.loads(x) for x in
         Path(row4["trajectory_file"]).read_text(
             encoding="utf-8").splitlines() if x.strip()]
h.check("拒绝理由进了轨迹",
        any("拒绝" in str(e.get("observation") or "") for e in traj4),
        str(traj4[:1]))
h.check("循环未死（后续轮继续）", row4["rounds_used"] == 3
        and len(gw4.calls) == 3)
h.check("verify 抓住越界痕迹（pwn.txt 不存在 → 过）",
        row4["first_pass"] is True and
        all(d["rc"] == 0 for d in row4["verify"]))

print("\n[C2] exec 端口注入缝（PEXEC.set_default）")
from agent_stack.ports import exec as PEXEC  # noqa: E402
from agent_stack import wiring  # noqa: E402
PEXEC.set_default(FakeExec(default=ExecResult(0, "fake-out", "", False, 0.0)))
try:
    obs, meta = RB.run_command("cat report.md",
                               Path(tempfile.mkdtemp(prefix="react-c2-")))
finally:
    wiring.install("prod")     # 端口默认位的复位走 wiring（_fixtures 同款）
h.check("注入缝生效：observation 带假输出", "fake-out" in obs, obs[:120])
h.check("rc 记账", meta.get("rc") == 0, str(meta))

print("\n[C3] 被拒命令算不过（verify 侧）")
ok, detail = RB.run_verify({"acceptance": {"verify_commands": [
    "sudo -n id", _py_cmd("import sys; sys.exit(0)")]}},
    Path(tempfile.mkdtemp(prefix="react-c3-")))
h.check("verify：拒≠过", ok is False)
h.check("verify：拒绝条目 rc=-1 且带理由", detail[0]["rc"] == -1
        and "sudo" in detail[0]["refused"], str(detail))
h.check("verify：正常条目 rc=0", detail[1]["rc"] == 0, str(detail))

print("\n[D] 供给错误（ERR 前缀 → llm_error，不重试）")
from agent_stack.gateways.model import ERR as ERR_MARK  # noqa: E402
with fake_llm([ERR_MARK + " 所有候选都在冷却中（最早 30s 后）"]) as gw5:
    row5 = RB.run_react(TASK_OK, k=1, executor="fake", repo_root=ROOT)
h.check("outcome=llm_error", row5["outcome"] == "llm_error")
h.check("phase=failed", row5["phase"] == "failed")
h.check("不重试（只调 1 次）", len(gw5.calls) == 1, str(len(gw5.calls)))
h.check("infra_events≥1（失败调用进了账）", row5["infra_events"] >= 1,
        str(row5["infra_events"]))
h.check("call_fail_rate=1.0", row5["call_fail_rate"] == 1.0)

print("\n[E] prompt 组装与解析")
p = RB.build_prompt(TASK_OK, Path("/tmp/wd"), [], 1, 15)
h.check("prompt 带目标", "report.md" in p and TASK_OK["goal"] in p)
h.check("prompt 带验收命令（原样）",
        TASK_OK["acceptance"]["verify_commands"][0] in p)
h.check("prompt 带 ReAct 协议", "Action:" in p and "Final:" in p)
kind, payload, _t = RB.parse_reply("Thought: x\nAction: echo hi")
h.check("解析 Action", kind == "action" and payload == "echo hi")
kind, payload, _t = RB.parse_reply("Thought: x\nFinal: done")
h.check("解析 Final", kind == "final" and payload == "done")
kind, payload, _t = RB.parse_reply("随便说两句")
h.check("无协议行 → none", kind == "none" and "格式" in payload)
kind, payload, _t = RB.parse_reply("Thought: a\nAction: x\nFinal: y")
h.check("Action/Final 同现取靠后的 Final", kind == "final"
        and payload == "y")

n = h.summary()
sys.exit(n)
