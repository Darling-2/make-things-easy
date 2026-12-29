#!/usr/bin/env python3
"""会话连续性 / 化身句柄 / 非 Hermes 压缩交接遥测专项测试。

全部用临时目录与假驱动，不起真进程、不连网、不碰真实 ~/.hermes 或
~/.codebuddy（HOME 与 AGENT_STACK_SESSION_ITEMS_DB 均按用例隔离）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack.agents import context as CTX  # noqa: E402
from agent_stack.agents import handoff as HF  # noqa: E402
from agent_stack.agents import session as S  # noqa: E402
from agent_stack.agents import shell as SHELL  # noqa: E402
from agent_stack.agents.drivers.base import RunRequest, RunResult  # noqa: E402
from agent_stack.agents.drivers.session_history import (  # noqa: E402
    SessionHistoryDriver, _turn_items, session_key)
from agent_stack.ports.session import SessionStore, is_local_handle  # noqa: E402
from agent_stack.store.session_items import SessionItems  # noqa: E402
from agent_stack.store import transcripts as TR  # noqa: E402


class _StatelessFakeDriver:
    """模拟 OpenAI 兼容无状态 API：永远不返回 session_id，每轮只带 prompt。"""

    name = "fake-api"
    default_model = "m-test"

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.resumes: list[str] = []

    def run(self, req: RunRequest) -> RunResult:
        self.prompts.append(req.prompt)
        self.resumes.append(req.resume)
        out = f"answer-{len(self.prompts)}"
        return RunResult(
            rc=0, out=out, model="m-test", session_id="",
            input_tokens=20, output_tokens=5,
            conversation=[
                {"role": "system", "content": "system-role"},
                {"role": "user", "content": req.prompt},
                {"role": "assistant", "content": out},
            ])


class _FakeLLM:
    def complete_json(self, prompt: str, **kw) -> dict:
        return {"goal": "继续完成原目标", "done": ["完成甲"],
                "next_step": "继续执行剩余步骤乙"}


class SessionContinuityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="sess-cont-")
        self.base = Path(self._tmp.name)
        self.topics_root = self.base / "topics"
        self.home = self.base / "home"
        self.topics_root.mkdir(parents=True)
        self.home.mkdir(parents=True)
        self._env = patch.dict(os.environ, {
            "HOME": str(self.home),
            # Windows 的 Path.home() 优先读 USERPROFILE 而非 HOME，两者都钉住。
            "USERPROFILE": str(self.home),
            "AGENT_STACK_HOME": str(self.home),
            "AGENT_STACK_TOPICS": str(self.topics_root),
            "AGENT_STACK_SESSION_ITEMS_DB": str(self.base / "items.db"),
            "AGENT_STACK_GUARDRAILS": "off",
            "AGENT_STACK_LESSONS": "0",
            # 单测隔离多路供应池改派策略，只验会话连续性本身（干净检出默认开池）。
            "AGENT_STACK_SUPPLY_POOL": "0",
            "AGENT_STACK_GLOBAL_DAILY_MAX_CALLS": "100000000",
            "AGENT_STACK_GLOBAL_DAILY_MAX_TOKENS": "100000000000",
        })
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_incarnation_lifecycle(self) -> None:
        st = SessionStore(self.topics_root)
        h1 = st.incarnation("t", "root:u:executor")
        self.assertTrue(is_local_handle(h1))
        self.assertEqual(st.incarnation("t", "root:u:executor"), h1)
        h2 = st.incarnation("t", "root:u:executor", fresh=True)
        self.assertNotEqual(h1, h2)
        self.assertEqual(st.incarnation("t", "root:u:executor"), h2)
        st.record("t", "root:u:executor", h1, "m", "new")
        st.record("t", "root:u:executor", h2, "m", "handoff")
        self.assertEqual(st.get("t", "root:u:executor"), h2)
        self.assertEqual(HF.handoff_count(st, "t", "root:u:executor"), 1)

    def test_stateless_session_resumes_context_and_rotates_cleanly(self) -> None:
        fake = _StatelessFakeDriver()
        store = SessionStore(self.topics_root)
        slot = ("topic-cont", "root:u1:executor:task:t1")
        with patch.object(SHELL, "resolve",
                          return_value=SHELL.ShellDecision(
                              "driver", fake, {"shell": "t", "backend": "api"})):
            r1 = S.run("executor", "第一轮任务正文", self.base,
                       session=slot, store=store)
            self.assertEqual(r1.rc, 0, r1.error)
            self.assertTrue(r1.session_id.startswith("local-"), r1.session_id)
            self.assertEqual(store.get(*slot), r1.session_id)
            self.assertEqual(fake.resumes[0], "")

            r2 = S.run("executor", "第二轮修改意见", self.base,
                       session=slot, store=store)
            self.assertEqual(r2.rc, 0, r2.error)
            self.assertEqual(r2.session_id, r1.session_id)
            # 同一条会话：第二轮拿到了第一轮的输入与输出（真实上下文延续）。
            self.assertIn("此前对话", fake.prompts[1])
            self.assertIn("第一轮任务正文", fake.prompts[1])
            self.assertIn("answer-1", fake.prompts[1])
            self.assertEqual(fake.prompts[1].count("第一轮任务正文"), 1)
            # 第二轮不要把假化身句柄塞给远端 API。
            self.assertEqual(fake.resumes[1], "")

            # handoff：旧会话/转录按旧 session_id 可读，轮换后新句柄接管槽位。
            pkg = HF.summarize(role="executor", task_id="t1", topic="topic-cont",
                               workstream="u1", session_id=r1.session_id,
                               goal="继续完成原目标", cwd=self.base,
                               llm=_FakeLLM(), resume=None)
            r3 = HF.rotate(role="executor", cwd=self.base, pkg=pkg, store=store,
                           session=slot, model="m-test", sandbox=False)
            self.assertEqual(getattr(r3, "rc", 1), 0, getattr(r3, "error", ""))
            new_sid = r3.session_id
            self.assertTrue(new_sid.startswith("local-") and new_sid != r1.session_id)
            self.assertEqual(store.get(*slot), new_sid)
            self.assertEqual(HF.handoff_count(store, *slot), 1)
            # 接替者拿到交接包（含 next_step），但没有被灌入旧会话的原始回放块。
            self.assertIn("继续执行剩余步骤乙", fake.prompts[-1])
            self.assertNotIn("此前对话", fake.prompts[-1])

            # 会话记录精准对应：按 session_id 过滤各自只拿自己那任的轮次。
            m_old = TR.messages(store.root, "topic-cont", slot[1],
                                session_id=r1.session_id)
            m_new = TR.messages(store.root, "topic-cont", slot[1],
                                session_id=new_sid)
            old_txt = "\n".join(x["content"] for x in m_old)
            new_txt = "\n".join(x["content"] for x in m_new)
            self.assertIn("第二轮修改意见", old_txt)
            self.assertNotIn("继续执行剩余步骤乙", old_txt)
            self.assertIn("继续执行剩余步骤乙", new_txt)
            self.assertNotIn("第二轮修改意见", new_txt)
            self.assertTrue(r2.resumed)

    def test_history_wrapper_no_cumulative_duplication(self) -> None:
        # 贴近 api_agent 的真实形状：每次 conversation 只有当前 run 的消息，
        # 且第一条 user 含拼接的回放文本。
        class _ApiLikeDriver:
            name = "apilike"

            def __init__(self) -> None:
                self.seen: list[str] = []

            def run(self, req: RunRequest) -> RunResult:
                self.seen.append(req.prompt)
                out = f"ans{len(self.seen)}"
                return RunResult(rc=0, out=out, conversation=[
                    {"role": "system", "content": "sys"},
                    {"role": "user", "content": req.prompt},
                    {"role": "assistant", "content": out}])

        db = Path(self.base / "hist.db")
        inner = _ApiLikeDriver()
        drv = SessionHistoryDriver(inner, db)
        req1 = RunRequest(role="executor", prompt="问题一", cwd=self.base,
                          topic="t", key="k", history_key="inc:hk1")
        req2 = RunRequest(role="executor", prompt="问题二", cwd=self.base,
                          topic="t", key="k", history_key="inc:hk1")
        self.assertEqual(session_key(req1), "inc:hk1")
        drv.run(req1)
        r2 = drv.run(req2)
        self.assertTrue(r2.ok)
        self.assertEqual(r2.meta.get("session_items_replayed"), 2)
        self.assertIn("问题一", inner.seen[1])
        self.assertIn("ans1", inner.seen[1])
        with SessionItems("inc:hk1", db) as s:
            items = s.get_items()
        self.assertEqual(len(items), 4, str(items))
        # 存的第二条 user 是干净的原始 prompt，不嵌回放块。
        users = [i["content"] for i in items if i["role"] == "user"]
        self.assertEqual(users, ["问题一", "问题二"], str(users))

        # _turn_items 对多步工具循环只保留首个 user 之后的增量。
        items = _turn_items([
            {"role": "system", "content": "s"},
            {"role": "user", "content": "本轮提问"},
            {"role": "assistant", "content": "调工具"},
            {"role": "user", "content": "TOOL_RESULT x"},
            {"role": "assistant", "content": "完成"},
        ], prompt="本轮提问", out="完成")
        self.assertEqual([i["content"] for i in items],
                         ["本轮提问", "调工具", "TOOL_RESULT x", "完成"])

    def test_non_hermes_budget_compression_rules(self) -> None:
        t = CTX.ContextTracker(dbs=[self.base / "no-such-hermes.db"],
                               window=1000, compress_limit=2)
        CTX.record_turn_meter(session_id="s-api", topic="t", meter_root=self.topics_root,
                              context_tokens=5000, compressions_delta=1,
                              comp_known=True, output_tokens=30)
        b1 = t.budget("s-api", topic="t", meter_root=self.topics_root)
        self.assertFalse(b1.should_handoff, b1.explain())  # 超窗但只压了 1 次，不换人
        CTX.record_turn_meter(session_id="s-api", topic="t", meter_root=self.topics_root,
                              context_tokens=600, compressions_delta=1,
                              comp_known=True, output_tokens=40)
        b2 = t.budget("s-api", topic="t", meter_root=self.topics_root)
        self.assertTrue(b2.should_handoff, b2.explain())
        self.assertEqual(b2.compress_count, 2)
        self.assertIn("压缩 2 次", b2.explain())

        # 压缩遥测不可用时，真实上下文占用超窗兜底；压缩遥测可用则不超窗抢跑。
        CTX.record_turn_meter(session_id="s-nocomp", topic="t", meter_root=self.topics_root,
                              context_tokens=1500, comp_known=False)
        self.assertTrue(t.budget("s-nocomp", topic="t",
                                 meter_root=self.topics_root).should_handoff)
        # 不注入 topic/meter_root 的纯 dbs 测试不碰文件系统。
        self.assertFalse(t.budget("s-nocomp").should_handoff)

        ctx_tok, delta, known = CTX.api_meter_observation(
            {"session_compress": {"enabled": True, "compressions": 2}},
            [{"role": "user", "content": "短文本"}])
        self.assertEqual(delta, 2)
        self.assertTrue(known)
        self.assertIsNotNone(ctx_tok)

    def test_codebuddy_context_meter_reads_real_schema(self) -> None:
        sid = "01a2b6ff-1111-7bf3-b3ea-f8ed0b3a5d41"
        d = self.home / ".codebuddy" / "projects" / "proj-slug"
        d.mkdir(parents=True)
        rows = [
            {"type": "context-usage", "contextTokens": 50000},
            {"type": "context-usage", "contextTokens": 65000},
            # 严格收缩（65000 -> 20000，差 45000 ≥ 20000 且 ≤ 一半）计 1 次压缩。
            {"type": "context-usage", "contextTokens": 20000},
            # 普通增长不计。
            {"type": "context-usage", "contextTokens": 24000},
            {"type": "summary", "providerData": {"source": "initial-user-message"}},
        ]
        (d / f"{sid}.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\nnot-json\n",
            encoding="utf-8")
        ctx, comp, known = CTX.codebuddy_context_meter(sid)
        self.assertEqual((ctx, comp, known), (24000, 1, True))
        self.assertEqual(CTX.codebuddy_context_meter("nonexistent-sid"),
                         (0, 0, False))


    def test_quad_run_session_handoffs_stateless_api_after_two_compressions(self) -> None:
        from agent_stack.contracts.unit import QuadPhase
        from agent_stack.flow.quad_runner import QuadContext, _run_session
        from agent_stack.store.quad import QuadStore
        from agent_stack.store.topic import TopicStore, tag_for

        class _CompressingApiDriver:
            name = "compress-api"
            default_model = "m-api"

            def __init__(self) -> None:
                self.calls: list[dict] = []

            def run(self, req: RunRequest) -> RunResult:
                self.calls.append({"prompt": req.prompt, "resume": req.resume})
                if "按这个 schema 输出 JSON" in req.prompt:
                    body = json.dumps(
                        {"goal": "继续原目标", "done": ["完成前两轮"],
                         "next_step": "执行压缩后的下一步任务"},
                        ensure_ascii=False)
                    return RunResult(rc=0, out=body, model="m-api",
                                     session_id="")
                n = len(self.calls)
                out = f"turn-{n}-done"
                return RunResult(
                    rc=0, out=out, model="m-api", session_id="",
                    input_tokens=100, output_tokens=10,
                    # 每轮各发生 1 次摘要压缩（SessionCompressor 单轮口径）。
                    meta={"session_compress": {"enabled": True, "compressions": 1}},
                    conversation=[
                        {"role": "system", "content": "sys"},
                        {"role": "user", "content": req.prompt},
                        {"role": "assistant", "content": out}])

        fake = _CompressingApiDriver()
        tstore = TopicStore(self.topics_root)
        tname = "quad-api-cont"
        tstore.create(tname, "root goal", tag_for("human"))
        tstore.ensure_workspace(tname)
        tstore.set_phase(tname, "received", engine_version="quad_step_v1",
                         unit_id="root", root_topic_id="root")
        qs = QuadStore(tstore, tname)
        qs.init_root("root", "root goal", {"root_goal": "root goal"})
        qs.transition("root", QuadPhase.MICRO_PLANNING.value)
        qs.transition("root", QuadPhase.EXECUTING.value,
                      mode=QuadPhase.EXECUTING.value)
        ctx = QuadContext(
            topics=tstore, topic=tname, root_id="root",
            llm=lambda *a, **k: {}, session=None, checker=lambda *a, **k: {},
            max_check_rounds=2, max_units=10, max_depth=2,
            require_independent_checker=False)
        ctx.session = lambda role, prompt, cwd, **kw: S.run(role, prompt, cwd, **kw)
        task = {"id": "t1", "goal": "推进任务", "write_set": [],
                "verify_commands": []}

        with patch.object(SHELL, "resolve",
                          return_value=SHELL.ShellDecision(
                              "driver", fake, {"shell": "t", "backend": "api"})):
            u = qs.load("root")
            out1, _ = _run_session(ctx, u, "executor", "初始执行任务", self.base,
                                   task=task)
            self.assertEqual(out1, "turn-1-done")
            slot = (tname, "root:root:executor:task:t1")
            st = SessionStore(ctx.topics.root)
            sid1 = st.get(*slot)
            self.assertTrue(sid1.startswith("local-"), sid1)

            # 第 2 轮：压缩仅 1 次，不交接；续同一句柄且 prompt 含上一轮上下文。
            out2, _ = _run_session(ctx, qs.load("root"), "executor", "第二轮任务",
                                   self.base, task=task)
            self.assertEqual(out2, "turn-2-done")
            self.assertEqual(st.get(*slot), sid1)
            self.assertIn("此前对话", fake.calls[1]["prompt"])
            self.assertIn("turn-1-done", fake.calls[1]["prompt"])

            # 第 3 轮前已累计 2 次压缩 → 触发真实 _handoff_session → 新句柄接替。
            out3, _ = _run_session(ctx, qs.load("root"), "executor", "第三轮任务",
                                   self.base, task=task)
            sid2 = st.get(*slot)
            self.assertTrue(sid2.startswith("local-") and sid2 != sid1,
                            f"{sid1} -> {sid2}")
            self.assertEqual(HF.handoff_count(st, *slot), 1)
            # 最后一次模型调用是 rotate 的新会话：拿到交接包 next_step，
            # 不拿旧会话原始回放；交接前还给旧会话发了自总结请求。
            self.assertIn("按这个 schema 输出 JSON", fake.calls[2]["prompt"])
            self.assertIn("执行压缩后的下一步任务", fake.calls[-1]["prompt"])
            self.assertNotIn("此前对话", fake.calls[-1]["prompt"])
            self.assertIsNotNone(out3)


if __name__ == "__main__":
    unittest.main()
