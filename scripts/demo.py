#!/usr/bin/env python3
"""demo.py — 30 秒零密钥演示：让真实 Quad 控制面跑完一条完整交付链。

为什么需要
----------
Agent Stack 的机制很多（C1/C2/E1/C3/C4/F1、项目级工作区、verify 闸、
任务书、评分卡、交付包），但首次使用者没有模型 key 就看不到它做什么。
本演示用确定性的 fake llm / session / checker 注入 QuadContext：

  · **控制面是真的**：intake、Quad 状态机、闸门、verify 命令、评分卡、
    交付收口全走生产代码，没有一行"模拟通过"的捷径；
  · **验收是真的**：fake agent 写出的是可运行的 Python 模块与 unittest，
    verify 命令由控制面真实执行，失败就会真的打回；
  · **零密钥 / 零网络 / 零随机**：复用 eval_paper 已验证的隔离环境，
    不碰用户配置、不写用户 HOME、不发任何 API 请求。

用法：
    python3 scripts/demo.py
    python3 scripts/demo.py --json
    python3 scripts/demo.py --keep /tmp/agent-stack-demo   # 保留工作区查看产物

诚实边界：llm/session/checker 是剧本（mode=fake），只演示控制面与机制，
不构成真实模型能力或"比单 agent 更强"的证据。真跑请按 README Quick start
配置模型后端。
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

_SELF = Path(__file__).resolve()
sys.path.insert(0, str(_SELF.parent))
sys.path.insert(0, str(_SELF.parents[1] / "src"))

import eval_paper as EP  # noqa: E402  复用已验证的隔离环境/配置暂存

GOAL = "Deliver a tiny cross-platform greeting package with a CLI and passing unit tests"

GREETING_PY = '''"""Tiny cross-platform greeting library (demo artifact)."""


def greet(name: str, lang: str = "en") -> str:
    if not name or not name.strip():
        raise ValueError("name must not be empty")
    who = name.strip()
    templates = {"en": "Hello, {who}!", "zh": "你好，{who}！"}
    return templates.get(lang, templates["en"]).format(who=who)


if __name__ == "__main__":
    import sys
    print(greet(sys.argv[1] if len(sys.argv) > 1 else "world"))
'''

TEST_PY = '''import unittest
from greeting import greet


class GreetTests(unittest.TestCase):
    def test_english(self):
        self.assertEqual(greet("Ada"), "Hello, Ada!")

    def test_chinese(self):
        self.assertEqual(greet("小明", "zh"), "你好，小明！")

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            greet("   ")


if __name__ == "__main__":
    unittest.main()
'''

README_PY = '''# greeting

Tiny greeting library produced by the Agent Stack demo (fake agent, real control plane).

    python3 greeting.py Ada
    python3 -m unittest -q test_greeting.py
'''

ARTIFACTS = {
    "greeting.py": GREETING_PY,
    "test_greeting.py": TEST_PY,
    "README.md": README_PY,
}
# shell 执行 verify 命令：解释器路径可能含空格（如宿主 runtime 目录），必须引号包裹。
# Windows cmd 不认 POSIX 单引号（shlex.quote 会把 C:\... 包成单引号并当命令名），
# 用 list2cmdline 生成 cmd 可解析的双引号命令。
if os.name == "nt":
    VERIFY_CMD = subprocess.list2cmdline(
        [sys.executable, "-m", "unittest", "-q", "test_greeting.py"])
else:
    VERIFY_CMD = f"{shlex.quote(sys.executable)} -m unittest -q test_greeting.py"


def _demo_context(store, topic: str, root_id: str, counters: dict):
    """注入确定性剧本；只有 llm/session/checker 是假的，其余全是生产实现。"""
    from types import SimpleNamespace

    from agent_stack.flow.quad_runner import QuadContext

    def llm(prompt, **kw):
        counters["llm_calls"] = counters.get("llm_calls", 0) + 1
        kind = str(kw.get("kind") or "")
        if kind == "plan":
            return {
                "schema": "micro_plan_v2", "mode": "executing",
                "parallel_enabled": False, "max_parallel": 1,
                "tasks": [{
                    "id": "build", "kind": "executor",
                    "purpose": "实现 greeting 模块、CLI 与单元测试",
                    "goal": GOAL,
                    "deliverable": "、".join(ARTIFACTS),
                    "write_set": list(ARTIFACTS),
                    "verify_commands": [VERIFY_CMD],
                    "verify_timeout_s": 60,
                    "depends_on": [], "parallel": False,
                }],
            }
        if kind == "macro":
            return {"subdivide": False,
                    "reason": "单原子任务已交付并验绿，直接收尾"}
        raise RuntimeError(f"demo 剧本没有 kind={kind!r} 的应答")

    def session(role, prompt, cwd, **kw):
        counters["sessions"] = counters.get("sessions", 0) + 1
        cwd = Path(cwd)
        if role == "executor":
            for name, content in ARTIFACTS.items():
                (cwd / name).write_text(content, encoding="utf-8")
        elif role == "assembler":
            (cwd / "ASSEMBLY-REPORT.md").write_text(
                "# 汇总报告\n\n## 结论\n已交付 greeting 模块与单元测试。\n\n"
                "## 交付物\ngreeting.py、test_greeting.py、README.md\n\n"
                "## 验证\n" + VERIFY_CMD + " 通过。\n\n"
                "## 限制\n演示用 fake agent，不代表真实模型能力。\n",
                encoding="utf-8")
        elif role == "explorer":
            (cwd / "research.md").write_text("demo research\n", encoding="utf-8")
        else:
            raise RuntimeError(f"demo 剧本没有角色 {role!r} 的会话脚本")
        return SimpleNamespace(
            rc=0, out="demo 剧本：产物已写出\nDONE", model="demo-fake",
            input_tokens=120, output_tokens=40, elapsed=0.05,
            session_id=f"demo-fake-{counters['sessions']}")

    def checker(*a, **kw):
        counters["checker_calls"] = counters.get("checker_calls", 0) + 1
        # 单家族降级时控制面要求 confidence 与 evidence_coverage 双数值评分
        # 才能核对 0.75 阈值（缺任何一项 fail-closed 降为返工）。
        return {"verdict": "pass", "confidence": 1.0,
                "evidence_coverage": 1.0,
                "reasons": ["demo 剧本：闸门复核通过"]}

    return QuadContext(topics=store, topic=topic, root_id=root_id,
                       llm=llm, session=session, checker=checker,
                       max_check_rounds=2, max_units=10, max_depth=2)


def _collect_demo_events(ev_file: Path) -> dict:
    """解析 root 单元 events.jsonl，汇总事件名/相位/验收文本/评分卡/终审。"""
    events: list[str] = []
    phases: list[str] = []
    verify_text = ""
    scorecard: dict = {}
    final_verify: dict = {}
    diagnostics: list[dict] = []
    if ev_file.exists():
        for line in ev_file.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except ValueError:  # noqa: swallow（事件账最后一行的半截 JSON 忽略，不影响演示汇总）
                continue
            ev = str(row.get("event", ""))
            if ev.startswith("unit."):
                events.append(ev)
            if ev == "unit.phase" and row.get("to"):
                phases.append(str(row["to"]))
            elif ev == "unit.task.completed" and row.get("verify"):
                verify_text = str(row["verify"])
            elif ev == "unit.delivery.scorecard":
                scorecard = row
            elif ev == "unit.delivery.final_verify":
                final_verify = row
            elif ev in ("unit.infra", "unit.error", "unit.task.policy_rejected",
                        "unit.task.verify_failed"):
                diagnostics.append(row)
    return {"events": events, "phases": phases, "verify_text": verify_text,
            "scorecard": scorecard, "final_verify": final_verify,
            "diagnostics": diagnostics}


def _copy_keep(workspace: Path, keep_dir: str, result: dict) -> None:
    """把演示工作区复制到 --keep 目录（已存在先删），并记录 kept_at。"""
    dest = Path(keep_dir).expanduser()
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(workspace, dest)
    result["kept_at"] = str(dest)


def _demo_succeeded(final_topic, unit, workspace: Path) -> bool:
    """演示成功判据：topic 关闭、root 单元 COMPLETED、产物文件都在。"""
    return (final_topic.phase == "closed"
            and unit.phase == "COMPLETED"
            and all((workspace / p).is_file() for p in ARTIFACTS))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="demo",
                                 description="30 秒零密钥演示：真实 Quad 控制面 + 真实 verify")
    ap.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    ap.add_argument("--keep", metavar="DIR", help="把演示工作区复制到指定目录")
    ap.add_argument("--goal", default=GOAL, help="自定义目标文案（剧本产物不变）")
    args = ap.parse_args(argv)

    repo_root = _SELF.parents[1]
    tmp = Path(tempfile.mkdtemp(prefix="agent-stack-demo-"))
    t0 = time.time()
    counters: dict = {}
    try:
        with EP.run_env(tmp, executor="fake", repo_root=repo_root) as home:
            EP.stage_config(repo_root, home / "config", "Q1", None, offline=True)
            store = EP._new_store(home / "topics")
            from agent_stack.flow import intake, quad_runner
            from agent_stack.runtime.capacity import api_pressure_fixture
            ir = intake.submit(args.goal, origin="human",
                               submitted_by="agent-stack-demo",
                               note="demo:zero-key", name="demo-greeting",
                               store=store)
            if not ir.ok:
                raise RuntimeError(f"demo 提交失败：{ir.topic.name}")
            topic = ir.topic.name
            root_id = str(store.load(topic).unit_id or "")
            ctx = _demo_context(store, topic, root_id, counters)
            with ExitStack() as stack:
                import agent_stack.gateways.model  # noqa: F401
                stack.enter_context(api_pressure_fixture())
                steps = 0
                while steps < 40:
                    if store.load(topic).phase in EP.TERMINAL_PHASES:
                        break
                    if ctx.store.load(root_id).terminal:
                        break
                    quad_runner.step(topic, topics=store, ctx=ctx)
                    steps += 1
            final_topic = store.load(topic)
            unit = ctx.store.load(root_id)
            workspace = store.dir(topic) / "workspace"
            ev_file = store.dir(topic) / "nodes" / root_id / "events.jsonl"
            collected = _collect_demo_events(ev_file)
            events = collected["events"]
            phases = collected["phases"]
            verify_text = collected["verify_text"]
            scorecard = collected["scorecard"]
            final_verify = collected["final_verify"]
            result = {
                "mode": "fake",
                "capability_claim": False,
                "goal": args.goal,
                "topic": topic,
                "topic_phase": final_topic.phase,
                "unit_phase": unit.phase,
                "terminal_outcome": str(getattr(unit, "terminal_outcome", "") or ""),
                "steps": steps,
                "verify_command": VERIFY_CMD,
                "verify_display": "python3 -m unittest -q test_greeting.py",
                "verify_output": verify_text,
                "scorecard": scorecard.get("score"),
                "final_verify_ok": bool(final_verify.get("ok")),
                "artifacts": sorted(ARTIFACTS),
                "workspace": str(workspace),
                "phases": phases,
                "events": events,
                "counters": counters,
                "wall_s": round(time.time() - t0, 2),
                "api_keys": 0,
                "network_calls": 0,
                "diagnostics": collected.get("diagnostics", [])[-6:],
            }
            if args.keep:
                _copy_keep(workspace, args.keep, result)
            ok = _demo_succeeded(final_topic, unit, workspace)
            if not ok:
                summary = {
                    "topic_phase": final_topic.phase,
                    "unit_phase": unit.phase,
                    "steps": steps,
                    "verify_output": verify_text,
                    "events_tail": events[-16:],
                    "diagnostics": result.get("diagnostics", []),
                }
                print("demo failure diagnostics: " + json.dumps(
                    summary, ensure_ascii=False), file=sys.stderr)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                _print_human(result)
            return 0 if ok else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _print_human(r: dict) -> None:
    line = "=" * 68
    print(line)
    print("  Agent Stack · 30 秒零密钥演示（fake 剧本 / 真实控制面 / 真实 verify）")
    print(line)
    print(f"  目标    : {r['goal']}")
    print(f"  环境    : 0 API keys · 0 网络调用 · 0 第三方运行依赖")
    print()
    print("  控制面真实执行：")
    print("    Unit 状态链  : " + " → ".join(r["phases"]))
    print(f"    verify 命令  : {r['verify_display']}")
    for ln in r["verify_output"].splitlines():
        s = " ".join(ln.strip().split())
        if not s:
            continue
        prefix = r["verify_command"].split(" -m unittest", 1)[0]
        s = s.replace(prefix, "python3").replace("-" * 70, "")
        print("      " + " ".join(s.split()))
    print(f"    final_verify : {r['final_verify_ok']} · scorecard: {r['scorecard']}/100")
    print()
    print(f"  结果    : {r['topic_phase']} / {r['unit_phase']} · "
          f"{r['steps']} 步 · {r['wall_s']}s · "
          f"llm={r['counters'].get('llm_calls', 0)} "
          f"session={r['counters'].get('sessions', 0)} "
          f"checker={r['counters'].get('checker_calls', 0)}")
    print(f"  产物    : {', '.join(r['artifacts'])}")
    if r.get("kept_at"):
        print(f"  已保留  : {r['kept_at']}")
    print()
    print("  说明：llm/session/checker 是确定性剧本（mode=fake），仅演示机制，")
    print("        不代表真实模型能力。真实任务请配置模型后端后运行 agent-stack submit。")
    print(line)


if __name__ == "__main__":
    sys.exit(main())
