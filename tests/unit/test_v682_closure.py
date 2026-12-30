#!/usr/bin/env python3
"""v6.82 整系统闭环：审计遗留五项 + token 用量接缝。

  [A] scripts 层无裸 max_tokens 数值（全走 core.token_budget）
  [B] console 身份不可冒充：payload author/origin/who 被忽略
  [C] import 冻结路径第二梯队：env 改了路径跟随、重绑优先
  [D] limits digest 旋钮已删（无消费点不留会撒谎的旋钮）
  [E] dashboard op 全有入口、死 op 已删
  [F] token 用量接缝：网关 usage → 收集器 → Quad 预算结算
  [G] scripts 无裸 Path.home()：个人目录认 AGENT_STACK_HOME
  [H] PREREGISTRATION 豁免已删：协议重建落仓、代码引用有效、缺文件真红
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


class V682Closure(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="v682-")
        cls.home = Path(cls.tmp.name)
        cls.saved = {k: os.environ.get(k) for k in (
            "AGENT_STACK_HOME", "AGENT_STACK_TOPICS", "AGENT_STACK_LIFE_DIR",
            "AGENT_STACK_ROOT")}
        os.environ["AGENT_STACK_HOME"] = str(cls.home)
        os.environ["AGENT_STACK_TOPICS"] = str(cls.home / "topics")
        os.environ["AGENT_STACK_LIFE_DIR"] = str(cls.home / "life")
        os.environ.pop("AGENT_STACK_ROOT", None)

    @classmethod
    def tearDownClass(cls):
        for k, v in cls.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        cls.tmp.cleanup()

    # [A] scripts 裸预算扫描（负向：新写裸数字即红）
    def test_a_scripts_no_bare_max_tokens(self):
        pat = re.compile(
            r"max_tokens\s*[:=]\s*(?:int\s*=\s*)?\d"
            r"|\"max_tokens\":\s*\d"
            r"|chat\(prompt,\s*\d+,\s*\d+\)")
        bad = []
        for f in sorted((ROOT / "scripts").glob("*.py")):
            for i, ln in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                if pat.search(ln):
                    bad.append(f"{f.name}:{i}:{ln.strip()}")
        self.assertEqual(bad, [])
        from agent_stack.core import token_budget as TB
        self.assertGreater(TB.ADVISOR_TOKENS, 360)   # 旧 360 推理必空
        self.assertIn("ADVISOR_TOKENS", TB.__all__)
        self.assertIn("SMOKE_TOKENS", TB.__all__)

    # [B] 伪造 who/author/origin 不生效
    def test_b_console_identity_not_spoofable(self):
        from agent_stack.apps import console as CON
        from agent_stack.store.topic import TopicStore
        r = CON.action({"action": "submit", "goal": "伪造身份测试目标",
                        "author": "mallory", "who": "mallory",
                        "origin": "autonomous",
                        "submitted_by": "mallory"}, who="web")
        self.assertTrue(r["ok"], r)
        store = TopicStore()
        t = store.load(r["topic"])
        self.assertEqual(t.tag.origin, "human")        # 不是 autonomous
        # 服务端 actor 固定 dashboard-token；payload author 只作
        # claimed_author 备注，submitted_by 不可被自报身份冒充。
        self.assertEqual(t.tag.submitted_by, "dashboard-token")
        # intervene 的 author 同样只认服务端 actor
        r2 = CON.action({"action": "intervene", "topic": r["topic"],
                         "scope": "topic", "prompt": "补充说明",
                         "author": "mallory"}, who="web")
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r2["intervention"]["author"], "dashboard-token")
        # 死 op 已删（负向）；nh_resolve/nh_snooze 是保留的 API
        # 兼容别名（走 human_actions 审计链，见 needs_human 测试），
        # 不在此列——但非法 sig 仍 fail-closed。
        for dead in ("retry", "autonomy_tick", "autonomy_toggle"):
            out = CON.action({"action": dead, "topic": r["topic"]}, who="web")
            self.assertFalse(out["ok"], (dead, out))
        for alias in ("nh_resolve", "nh_snooze"):
            out = CON.action({"action": alias, "sig": "not-hex!"},
                             who="web")
            self.assertFalse(out["ok"], (alias, out))

    # [C] 冻结路径第二梯队跟随 env
    def test_c_frozen_paths_follow_env(self):
        from agent_stack import config
        from agent_stack.apps import activity
        from agent_stack.gateways.model import policy, probe, rateplan, usage
        from agent_stack.ops import docscheck
        from agent_stack.runtime import liveness
        other = self.home / "other-home"
        tree = self.home / "other-tree"
        (tree / "config").mkdir(parents=True)
        with patch.dict(os.environ, {"AGENT_STACK_HOME": str(other),
                                     "AGENT_STACK_ROOT": str(tree)}):
            self.assertEqual(config.HOME, other)
            self.assertEqual(config.HERMES, other / ".hermes")
            self.assertEqual(config.TOPICS, other / "topics")
            self.assertEqual(config.STACK, tree)
            self.assertEqual(config.CONFIG, tree / "config")
            self.assertEqual(activity.HERMES, other / ".hermes")
            self.assertEqual(liveness.HOME, other)
            self.assertEqual(liveness.PROFILES,
                             other / ".hermes" / "profiles")
            self.assertEqual(docscheck.STACK, tree)
            self.assertEqual(docscheck.HOME, other)
            self.assertEqual(policy.KIND_RANK_FILE,
                             tree / "config" / "model-rank-kind.json")
            self.assertEqual(rateplan.RATEPLAN_FILE,
                             tree / "config" / "rateplan.json")
            self.assertEqual(rateplan.MODEL_LIMITS_FILE,
                             tree / "config" / "model-limits.json")
            self.assertEqual(usage.STORE.root,
                             other / ".hermes" / "state" / "llm")
            self.assertEqual(probe.STORE.root,
                             other / ".hermes" / "state" / "llm")
            # 同路径同一实例（patch.object 契约）
            self.assertIs(usage.STORE, usage.STORE)
        # 显式重绑优先，删掉恢复动态
        config.CONFIG = self.home / "rebound"
        try:
            self.assertEqual(config.CONFIG, self.home / "rebound")
        finally:
            del config.CONFIG
        self.assertEqual(config.CONFIG, ROOT / "config")

    # [D] digest 旋钮删除
    def test_d_digest_knobs_deleted(self):
        from agent_stack import limits as L
        self.assertNotIn("digest_max_tokens", L.SAFE_FALLBACK["unit"])
        self.assertNotIn("digest_supplement_max_tokens",
                         L.SAFE_FALLBACK["unit"])
        disk = json.loads((ROOT / "config" / "limits.json")
                          .read_text(encoding="utf-8"))
        self.assertNotIn("digest_max_tokens", disk["unit"])
        with self.assertRaises(KeyError):
            L.set_value("unit.digest_max_tokens", 10, who="test")

    # [E] console op 与 dashboard 入口对照
    def test_e_dashboard_ops_have_entries(self):
        console = (ROOT / "src/agent_stack/apps/console.py").read_text(
            encoding="utf-8")
        html = ((ROOT / "dashboard/console.html").read_text(encoding="utf-8")
                + (ROOT / "dashboard/console.js").read_text(encoding="utf-8"))
        acts = set(re.findall(r'act == "([a-z_]+)"', console))
        for m in re.finditer(r'act in \(([^)]*)\)', console):
            acts |= set(re.findall(r'"([a-z_]+)"', m.group(1)))
        self.assertTrue(acts)
        # nh_resolve/nh_snooze 是 API 兼容别名（旧客户端 sig 面，
        # 走 human_actions 审计链），不是 UI 入口：dashboard 走
        # nh_do。其余 console op 必须都有 dashboard 入口。
        aliases = {"nh_resolve", "nh_snooze"}
        self.assertTrue(aliases <= acts, "兼容别名应保留在 console 面")
        self.assertIn("nh_do", html)
        missing = [a for a in sorted(acts - aliases) if a not in html]
        self.assertEqual(missing, [], f"无 dashboard 入口的 op: {missing}")

    # [F] 用量接缝：收集器 + 网关回报 + Quad 结算
    def test_f_usage_seam(self):
        from agent_stack.flow.quad_context import _metered
        from agent_stack.gateways.model import gateway as GW
        # 网关层：真发 HTTP 的尝试累进收集器，未知 usage 如实计
        client = GW._Client("http://127.0.0.1:9", "k", "test")
        with patch.object(GW, "paid_block_reason", return_value=""), \
                patch("agent_stack.gateways.model.rateplan.gate",
                      return_value=""), \
                patch("agent_stack.gateways.model.rateplan.release"), \
                patch.object(GW.usage, "record"), \
                patch.object(client, "_post",
                             return_value=("ok", 100, 40)):
            with _metered() as col:
                out = client.post("m", [{"role": "user", "content": "x"}],
                                  100, 10, 0.2)
            self.assertEqual(out, "ok")
            self.assertEqual((col["tokens_in"], col["tokens_out"],
                              col["model_calls"]), (100, 40, 1))
            self.assertEqual(col["unknown_usage_calls"], 0)
            with patch.object(client, "_post",
                              return_value=("ok", None, None)):
                with _metered() as col2:
                    client.post("m", [{"role": "user", "content": "x"}],
                                100, 10, 0.2)
            self.assertEqual(col2["unknown_usage_calls"], 1)
            # 探活不计派发成本
            with _metered() as col3:
                client.post("m", [{"role": "user", "content": "x"}],
                            100, 10, 0.2, probe=True)
            self.assertEqual(col3["model_calls"], 0)

        # Quad 层：_call_llm 结算真实 usage 到根 Unit（以前记 0）
        from agent_stack.flow import quad_runner as QR
        from agent_stack.gateways.model.attempts import current_meter
        from agent_stack.store.quad import QuadStore
        from agent_stack.store.topic import TopicStore, tag_for
        store = TopicStore()
        name = "v682-usage"
        store.create(name, "用量结算", tag_for("human"))
        store.ensure_workspace(name)
        store.set_phase(name, "received", engine_version="quad_step_v1",
                        unit_id="root", root_topic_id="root")
        QuadStore(store, name).init_root("root", "用量结算", {})

        def fake_llm(prompt, **kw):
            meter = current_meter.get()
            assert meter is not None, "派发点没挂 Meter"
            meter.record(1000, 500)    # 模拟网关回报
            meter.record(None, None)   # 一次未知 usage
            return {"ok": True}

        ctx = QR.QuadContext(topics=store, topic=name, root_id="root",
                             llm=fake_llm, session=lambda *a, **k: (0, ""),
                             checker=lambda *a, **k: {"verdict": "pass"})
        root = ctx.store.load("root")
        out = QR._call_llm(ctx, root, "规划")
        self.assertEqual(out, {"ok": True})
        usage = ctx.store.load("root").usage
        # 合一口径：未知 usage 按预留估算收费（不免费）+ 标注估算
        self.assertGreaterEqual(usage["tokens_in"], 1000)
        self.assertEqual(usage["tokens_out"], 500)
        self.assertEqual(usage.get("reserved_tokens", 0), 0)
        events = [json.loads(ln) for ln in
                  (ctx.store.root / "root" / "events.jsonl")
                  .read_text(encoding="utf-8").splitlines() if ln.strip()]
        settle = [e for e in events if e.get("event") == "unit.budget.settle"]
        self.assertTrue(settle)
        self.assertGreaterEqual(settle[-1]["actual_tokens"], 1500)
        self.assertIs(settle[-1]["usage_known"], False)
        metered = [e for e in events
                   if e.get("event") == "unit.budget.metered"]
        self.assertTrue(metered)
        self.assertEqual(metered[-1]["unknown_usage_calls"], 1)

    # [G] scripts 路径冻结收尾：裸 Path.home() 不认 AGENT_STACK_HOME，
    # 隔离环境会读/写真 ~/life、~/.hermes、~/topics。只许作
    # AGENT_STACK_HOME 的兜底出现（runtime.paths.home 同口径），
    # 或走 runtime.paths 推导。豁免：self_evolve/daily_digest
    # 由各自批次负责（daily_digest 的异地日志默认落真 ~/.hermes 是既有语义）。
    # eval_paper / react_baseline 已改用 runtime.paths.life_dir() 默认输出。
    def test_g_scripts_no_bare_path_home(self):
        import ast
        exempt = {"self_evolve.py", "daily_digest.py"}
        bad = []
        for f in sorted((ROOT / "scripts").glob("*.py")):
            if f.name in exempt:
                continue
            tree = ast.parse(f.read_text(encoding="utf-8"))
            parents = {c: n for n in ast.walk(tree)
                       for c in ast.iter_child_nodes(n)}
            for n in ast.walk(tree):
                if not (isinstance(n, ast.Call)
                        and isinstance(n.func, ast.Attribute)
                        and n.func.attr == "home"
                        and isinstance(n.func.value, ast.Name)
                        and n.func.value.id == "Path"):
                    continue
                # 合法形状：Path(os.environ.get("AGENT_STACK_HOME")
                # or Path.home())——向上找 Or 且含该 env 读取
                ok, cur = False, n
                while cur in parents:
                    cur = parents[cur]
                    if isinstance(cur, ast.BoolOp) and isinstance(
                            cur.op, ast.Or) and any(
                            isinstance(x, ast.Constant)
                            and x.value == "AGENT_STACK_HOME"
                            for x in ast.walk(cur)):
                        ok = True
                        break
                    if isinstance(cur, (ast.Assign, ast.FunctionDef)):
                        break
                if not ok:
                    bad.append(f"{f.name}:{n.lineno}")
        self.assertEqual(bad, [])

        # 行为：隔离 env 下独立脚本的 HOME/FIFO/MARKER 落隔离根
        import subprocess
        code = (
            "import importlib.util, pathlib, sys\n"
            "def load(name, path):\n"
            "    spec = importlib.util.spec_from_file_location(name, path)\n"
            "    m = importlib.util.module_from_spec(spec)\n"
            "    spec.loader.exec_module(m); return m\n"
            f"fit = load('fitness', {str(ROOT / 'scripts' / 'fitness.py')!r})\n"
            f"wake = load('wake', {str(ROOT / 'scripts' / 'wake.py')!r})\n"
            f"ua = load('ua', {str(ROOT / 'scripts' / 'user-activity.py')!r})\n"
            "print(fit.HOME); print(wake.FIFO); print(ua.MARKER)\n")
        env = {**os.environ, "AGENT_STACK_HOME": str(self.home)}
        env.pop("AGENT_STACK_LIFE_DIR", None)
        out = subprocess.run([sys.executable, "-c", code], env=env,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        lines = out.stdout.strip().splitlines()
        self.assertEqual(lines[0], str(self.home))
        self.assertEqual(lines[1], str(self.home / "life" / "wake"))
        self.assertEqual(
            lines[2],
            str(self.home / ".hermes" / "state" / "user-active.json"))

    # [H] PREREGISTRATION 豁免处置：历史协议按代码已实现口径重建落仓
    # （2026-12-22），docscheck 豁免表不再放行该路径——引用有效靠
    # 文件真存在，文件被删/改名必须真红（负向证明闸门没被豁免掏空）。
    def test_h_preregistration_exemption_removed(self):
        from agent_stack.ops import docscheck
        rel = "docs/research/paper-2027/PREREGISTRATION.md"
        self.assertNotIn(rel, docscheck._CODE_DOC_REF_ALLOWLIST)
        doc = ROOT / rel
        self.assertTrue(doc.is_file(), f"{rel} 不存在，代码引用失效")
        txt = doc.read_text(encoding="utf-8")
        self.assertIn("历史协议重建", txt)
        self.assertIn("2026-12-22", txt)
        for clause in ("## R2 ", "## R3 ", "## R5 "):
            self.assertIn(clause, txt)
        # 代码侧引用真指向该路径（不是文档自说自话）
        eval_src = (ROOT / "scripts" / "eval_paper.py").read_text(
            encoding="utf-8")
        self.assertIn(rel, eval_src)
        # 真实仓库扫描：该引用不再被报失效
        bad = [m for m in docscheck.stale_code_doc_refs(200, ROOT)
               if "PREREGISTRATION" in m["title"]]
        self.assertEqual(bad, [])
        # 负向：同一引用在缺文件的树里必须被点名（豁免确已删除）
        with tempfile.TemporaryDirectory() as td:
            tree = Path(td)
            (tree / "scripts").mkdir()
            (tree / "scripts" / "x.py").write_text(
                f'"""见 {rel} R2。"""\n', encoding="utf-8")
            found = docscheck.stale_code_doc_refs(200, tree)
            self.assertTrue(
                any("PREREGISTRATION" in m["title"] for m in found),
                f"缺文件未被报，豁免可能还在: {found}")


    # [I] src 裸 Path.home() 收口：只许既有豁免清单（逐项写明理由），
    # 清单与 AST 实际扫描严格一致（新增未登记/修好未删都红）。豁免均为
    # 宿主口径（服务安装根、宿主外置工具数据、展示脱敏、诊断兜底）；
    # 凡作用于控制面状态或会读取用户数据的路径必须走 runtime.paths
    # 或 AGENT_STACK_HOME 优先兜底形状。另做行为钉：隔离下 CodeBuddy
    # 上下文遥测不得读宿主真 ~/.codebuddy 转录。
    def test_i_src_bare_path_home_allowlisted(self):
        import ast
        allowed = {
            "apps/activity.py": "展示面剥宿主真家前缀脱敏，须比对真实家目录",
            "apps/bootstrap.py": "提示文案路径缩短（~ 展示）",
            "apps/console_core.py": "宿主外置 free-llm-stack 库有意不随隔离搬家",
            "apps/discovery.py": "AGENT_STACK_HOME/HOME 之后的最终兜底",
            "apps/swarm/doctor.py": "doctor 诊断宿主环境，注入 env 缺 HOME 时才兜底",
            "apps/swarm/doctor_a2a.py": "doctor 诊断宿主环境，注入 env 缺 HOME 时才兜底",
            "apps/swarm/doctor_gateway_providers.py": "doctor 诊断宿主环境兜底",
            "apps/swarm/doctor_ledgers.py": "doctor 诊断宿主环境兜底",
            "core/execution.py": "宿主 Hermes 二进制安装位置（不存在隔离副本）",
            "gateways/external/a2a_push.py": "AGENT_STACK_HOME 优先，Path.home() 仅兜底",
            "gateways/external/trigger_ledger.py": "AGENT_STACK_HOME/HOME 优先，仅无 env 时兜底",
            "gateways/message/denial_ledger.py": "AGENT_STACK_HOME/HOME 优先，仅无 env 时兜底",
            "ops/manager.py": "报告路径归一化剥宿主前缀，须比对真实家目录",
            "ops/service_runner.py": "Windows 服务安装根跟随宿主 LOCALAPPDATA/HOME",
            "ports/event.py": "端口层零依赖不 import runtime，AGENT_STACK_HOME 优先兜底",
            "ports/obslog.py": "端口层零依赖不 import runtime，AGENT_STACK_HOME 优先兜底",
            "ports/session.py": "端口层零依赖不 import runtime，AGENT_STACK_HOME 优先兜底",
            "ports/state.py": "端口层零依赖不 import runtime，AGENT_STACK_HOME 优先兜底",
            "runtime/paths.py": "规范入口 runtime.paths.home 自身的兜底",
            "runtime/sandbox_toolchain.py": "宿主路径可见性判断需同时收 HOME/隔离根/真家",
            "store/session_items.py": "AGENT_STACK_HOME/HOME 优先，Path.home() 仅兜底",
        }
        base = ROOT / "src" / "agent_stack"
        found = []
        for f in sorted(base.rglob("*.py")):
            rel = f.relative_to(base).as_posix()
            tree = ast.parse(f.read_text(encoding="utf-8"))
            if any(isinstance(n, ast.Call)
                   and isinstance(n.func, ast.Attribute)
                   and n.func.attr == "home"
                   and isinstance(n.func.value, ast.Name)
                   and n.func.value.id == "Path"
                   for n in ast.walk(tree)):
                found.append(rel)
        self.assertEqual(sorted(found), sorted(allowed),
                         "裸 Path.home() 清单变化：新增请走 paths.home()/"
                         "AGENT_STACK_HOME 兜底并在此登记理由；修好请删豁免")

        # 行为：隔离根下 CodeBuddy 遥测不读宿主真 ~/.codebuddy 转录
        from agent_stack.agents import context as CTX
        sid = "v682-isolated-codebuddy-sid"
        host_home = self.home / "host-home"
        d = host_home / ".codebuddy" / "projects" / "proj"
        d.mkdir(parents=True)
        (d / f"{sid}.jsonl").write_text(
            json.dumps({"type": "context-usage", "contextTokens": 42000})
            + "\n", encoding="utf-8")
        with patch.dict(os.environ, {"HOME": str(host_home)}):
            self.assertEqual(CTX.codebuddy_context_meter(sid), (0, 0, False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
