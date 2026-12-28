#!/usr/bin/env python3
"""v3 交接闭环单测 —— 证明 WP4 修的三件事，而不是"看起来改了"。

背景：自动交接（会话过长 → 总结 → 生成交接包 → 新 agent 代替它继续）是
用户明确要求的能力。改造前它有两处会让能力**静默失效**的 bug：

1. `rotate()` 用 `S.run(session=None)` 起新会话，于是新会话 id 从不落库，
   `(topic,key)` 槽里仍是那条超限的旧 id。下一轮 `act()` 又读到旧 id、
   又判超限、又交接——**交接死循环**，活永远干不完。
2. `act()` 交接轮硬编码 `done=False`，把新 agent 真的干完了也判成"只是交底"。
3. `facts()` 的验收命令来自 `verify_results` 的键；交接时手里没有返回码，
   于是 `verify_commands` 恒空，而它是必填段 → 每个交接包都被判降级，
   新 agent 拿不到"干到什么程度算过"。

这些都没有真 hermes 也能测：注入假 runner + 假 latest_session_id + 假 tracker。
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "src"))

from _fixtures import FakeLLM, FakeSessionStore, Harness, same_shape, tmp_home  # noqa: E402

H = Harness("v3 交接闭环")
check = H.check


class FakeTracker:
    """只有 `over` 里的会话 id 判超预算。用真 Budget，形状不分叉。"""

    def __init__(self, over):
        self.over = set(over)

    def budget(self, sid):
        from agent_stack.agents.context import Budget
        if sid in self.over:
            return Budget(session_id=sid, input_tokens=999999, window=1000,
                          reasons=("上下文已超窗口",))
        return Budget(session_id=sid, input_tokens=10, window=1000)


def _patch_session(new_sid="new-sid", out="已完成\nDONE"):
    """把 session.run 的三处真实 IO 换成假的，返回 (calls, restore)。"""
    from agent_stack.agents import session as S
    calls: list[list[str]] = []

    def fake_runner(cmd, cwd, env, timeout=0, since=None, session_id=""):
        calls.append([str(x) for x in cmd])
        return 0, out

    saved = (S.latest_session_id,)
    S.set_runner(fake_runner)
    S.set_llm(FakeLLM(), None)
    S.latest_session_id = lambda since, cwd="": new_sid

    def restore():
        S.set_runner(None)
        S.set_llm(None)
        S.latest_session_id = saved[0]

    return calls, restore


# ── Fix E：facts 列出验收命令 ────────────────────────────────
def test_facts_lists_commands():
    from agent_stack.agents import handoff as HF
    with tmp_home():
        f = HF.facts(Path("."), [], None, ["grep -q x f.txt", "test -s f.txt"])
        cmds = f["verify_commands"]
        check("facts 无返回码也列出验收命令", len(cmds) == 2, str(cmds))
        check("未记录的命令 rc=-1 且 note 说清楚",
              all(c["rc"] == -1 and "未记录" in c["note"] for c in cmds), str(cmds))
        f2 = HF.facts(Path("."), [], {"grep -q x f.txt": 0}, ["grep -q x f.txt"])
        check("有返回码时 rc 落实、note=上次实际返回",
              f2["verify_commands"][0]["rc"] == 0
              and f2["verify_commands"][0]["note"] == "上次实际返回",
              str(f2["verify_commands"]))


def test_summarize_pkg_keeps_verify():
    from agent_stack.agents import handoff as HF
    with tmp_home():
        # session_id="" → 无对话可总结，走事实包分支；仍应带上验收命令
        pkg = HF.summarize(role="executor", task_id="x", session_id="",
                           goal="把 f.txt 写出来", constraints=["只能改 f.txt"],
                           write_set=["f.txt"], verify_commands=["test -s f.txt"],
                           cwd=Path("."))
        missing = pkg.validate()
        check("交接包不再因 verify_commands 空而降级",
              "verify_commands" not in missing, str(missing))
        check("交接包正文里看得到验收命令",
              "test -s f.txt" in pkg.render(), pkg.render()[:200])


def test_summarize_with_transcript_builds_pkg():
    """**有对话可总结**的那条分支——2026-11-04 它是炸的，不是降级的。

    `HandoffPackage(**base, goal=…)`：`base` 里已经有 `goal` 和
    `constraints`，同一个参数给两遍 → TypeError。常驻循环撞上它时每 20 秒
    重演一次，而每次重演都已经付过一次真模型调用（摘要写在前面，炸在构造上）。
    上面那个用例用 `session_id=""` 走的是「没有对话」的早退分支，所以它一直绿。
    """
    import tempfile
    from unittest import mock
    from agent_stack.agents import handoff as HF
    from agent_stack.gateways import model as MODEL

    class Llm:
        """按 `complete_json` 的真接口手写（参数名和默认值都抄它），
        这样调用点传了桩没准备好的东西会立刻 TypeError，而不是静默少一段。

        接口一致不靠"抄得勤"：末尾 `same_shape` 那条直接对着真函数核参数集。
        2026-11-06 实测漂移过一次——真接口加了归因参数 `agent=`，这份手抄没跟上，
        而 TypeError 被 `summarize` 外面那层为"上游 502"写的 except 吃掉，
        表现成"摘要为空、一次都没问"，红的是三条不相干的断言。
        """

        def __init__(self, reply=None, boom=False):
            self.reply, self.boom, self.n = reply, boom, 0
            self.asked: list[dict] = []

        def complete_json(self, prompt, *, kind="chat", model="", system="",
                          max_tokens=1500, timeout=180, exclude_family="",
                          agent="", max_score=None, session_id=""):
            self.n += 1
            self.asked.append({"kind": kind, "agent": agent})
            if self.boom:
                raise RuntimeError("上游 502")
            return dict(self.reply)

    full = {"goal": "把 f.txt 写到验证命令过得去",
            # 模型复述了事实层那条（生产 2026-11-04 07:22 实测就是这样的重复），
            # 后面那条才是它新加的。
            "constraints": ["只能改 f.txt", "f.txt 之外都不许动"],
            "done": ["已写出 3 行"], "pending": ["补 tail 检查"],
            "decisions": [{"choice": "用 echo 追加", "reason": "够用"}],
            "failed_attempts": [{"what": "整文件重写", "why": "会盖掉别人的行"}],
            "external_deps": ["无"], "next_step": "跑 test -s f.txt",
            "forbidden": ["不许改 config/"], "evidence": ["文件存在且非空"]}

    work = Path(tempfile.mkdtemp(prefix="handoff-sum-"))
    (work / "f.txt").write_text("line1\nline2\nline3\n", encoding="utf-8")

    with tmp_home(), mock.patch("agent_stack.agents.context.transcript",
                                return_value="user: 继续\nassistant: 已写出 3 行"):
        try:
            llm = Llm(full)
            same_shape(H, llm, MODEL, "complete_json")
            try:
                pkg = HF.summarize(role="executor", task_id="x2", session_id="s-1",
                                   goal="把 f.txt 写出来", constraints=["只能改 f.txt"],
                                   write_set=["f.txt"],
                                   verify_commands=["test -s f.txt"],
                                   cwd=work, llm=llm)
                crashed = ""
            except TypeError as exc:
                pkg, crashed = None, f"{type(exc).__name__}: {exc}"
            check("有对话时造包不抛（重复关键字回归）", pkg is not None, crashed)
            if pkg is not None:
                check("摘要真的吃进了包里", pkg.next_step == "跑 test -s f.txt",
                      pkg.next_step)
                check("摘要复述的约束不重复列，新加的照样并列在事实层之后",
                      pkg.constraints == ["只能改 f.txt", "f.txt 之外都不许动"],
                      str(pkg.constraints))
                check("模型给的目标覆盖事实层的空占位",
                      pkg.goal == "把 f.txt 写到验证命令过得去", pkg.goal)
                check("段齐全的包不再被判降级", pkg.validate() == [],
                      str(pkg.validate()))
                check("一次成功就不重试", llm.n == 1, str(llm.n))
                check("交接摘要带归因（agent=handoff，供给排序按角色分账）",
                      llm.asked and all(a["agent"] == "handoff" for a in llm.asked),
                      str(llm.asked))

            boom = Llm(boom=True)
            try:
                pkg2 = HF.summarize(role="executor", task_id="x3", session_id="s-2",
                                     goal="把 f.txt 写出来",
                                     constraints=["只能改 f.txt"],
                                     write_set=["f.txt"],
                                     verify_commands=["test -s f.txt"],
                                     cwd=work, llm=boom, log=lambda m: None)
                crashed2 = ""
            except TypeError as exc:
                pkg2, crashed2 = None, f"{type(exc).__name__}: {exc}"
            check("模型两次都挂时仍产出交接包（不抛）", pkg2 is not None, crashed2)
            if pkg2 is not None:
                check("降级包里事实层的 goal 与约束还在",
                      pkg2.goal == "把 f.txt 写出来"
                      and pkg2.constraints == ["只能改 f.txt"],
                      f"{pkg2.goal}｜{pkg2.constraints}")
                check("降级原因写进 evidence（新 agent 看得见缺了什么）",
                      any("摘要缺段" in e for e in pkg2.evidence),
                      str(pkg2.evidence))
                check("两次尝试都走过", boom.n == 2, str(boom.n))
        finally:
            shutil.rmtree(work, ignore_errors=True)


# ── Fix A：fresh 会话顶掉旧 id ──────────────────────────────
def test_session_fresh_records_new_sid():
    from agent_stack.agents import session as S
    calls, restore = _patch_session()
    try:
        with tmp_home():
            store = FakeSessionStore()
            store.record("t1", "executor:w1", "old-sid", "m", "new")
            r = S.run("executor", "接手", Path("."),
                      session=("t1", "executor:w1"), store=store, fresh=True)
            joined = " ".join(calls[-1])
            check("fresh 会话不 --resume 旧 id", "--resume" not in joined, joined)
            check("fresh 会话把新 id 记到同一 (topic,key) 槽",
                  store.get("t1", "executor:w1") == "new-sid",
                  store.get("t1", "executor:w1"))
            check("旧 id 仍在历史里（只追加不删）",
                  any(h["id"] == "old-sid"
                      for h in store.history("t1", "executor:w1")),
                  str(store.history("t1", "executor:w1")))
            check("SessionResult 带回新 session_id",
                  r.session_id == "new-sid", r.session_id)
            calls.clear()
            S.run("executor", "继续", Path("."),
                  session=("t1", "executor:w1"), store=store)
            joined2 = " ".join(calls[-1])
            check("非 fresh 会话照常 --resume 最近 id",
                  "--resume" in joined2 and "new-sid" in joined2, joined2)
    finally:
        restore()


# ── Fix A+B：act() 打破交接死循环，且认交接轮的真实产出 ──────
def test_act_breaks_rehandoff_loop():
    from agent_stack.agents import handoff as HF
    from agent_stack.agents import session as S
    from agent_stack.agents.base import Agent, AgentTask
    calls, restore = _patch_session()
    try:
        with tmp_home():
            store = FakeSessionStore()
            store.record("t1", "executor:w1", "old-sid", "m", "new")
            ag = Agent()
            ag.role = "executor"
            ag.prompt_body = lambda task: "做 w1"
            task = AgentTask(goal="把 f.txt 写出来", cwd=Path("."),
                             write_set=["f.txt"],
                             verify_commands=["test -s f.txt"],
                             session=("t1", "executor:w1"), task_id="t1-w1",
                             topic="t1", workstream="w1")
            tracker = FakeTracker(over={"old-sid"})   # 只有旧会话超预算

            r1 = ag.act(task, store=store, tracker=tracker)
            check("第一轮触发交接", r1.handed_off is True, str(r1))
            check("交接轮认新 agent 的真实产出 DONE（不再硬编码 done=False）",
                  r1.done is True, f"done={r1.done} out={r1.out!r}")
            check("交接后 store 指向新会话",
                  store.get("t1", "executor:w1") == "new-sid",
                  store.get("t1", "executor:w1"))
            pkg = HF.load("t1-w1")
            check("落盘的交接包带验收命令（Fix E 端到端）",
                  bool(pkg and pkg.verify_commands),
                  str(pkg.verify_commands if pkg else None))

            calls.clear()
            r2 = ag.act(task, store=store, tracker=tracker)
            check("第二轮不再交接（死循环被打破）",
                  r2.handed_off is False, str(r2))
            check("第二轮 resume 新会话接着干",
                  any("--resume" in " ".join(c) and "new-sid" in " ".join(c)
                      for c in calls), str(calls))
    finally:
        restore()



# ── 2026-11-05 深查补钉 ─────────────────────────────────────
def test_budget_missing_session_does_not_handoff():
    """会话不在库里（刚起 / 被 prune）→ 判定不了，**不许**触发交接。

    原实现嘴上说"不当成超预算"，代码却把"无法判定"塞进 reasons ——
    should_handoff=True。每个新会话一上来就交接一次，交接出的新会话
    同样不在库里，下一轮再交接：库写入延迟就能滚成交接风暴。
    """
    from agent_stack.agents import context as CTX
    t = CTX.ContextTracker(dbs=[Path("/nonexistent/state.db")])
    b = t.budget("session-not-in-any-db")
    check("不在库里的会话不触发交接", not b.should_handoff, b.explain())
    check("理由为空（诚实说'无法判定'而不是编一条）",
          b.reasons == (), str(b.reasons))
    ok = t.budget("")
    check("空 session_id 照旧不交接", not ok.should_handoff, ok.explain())


def test_act_handoff_cap_blocks_instead_of_looping():
    """同一会话槽交接到 `flow.max_handoffs` 上限 → BLOCKED 转人工，不再交接。"""
    from agent_stack.agents import handoff as HF
    from agent_stack.agents import session as S
    from agent_stack.agents import base as BASE
    from agent_stack.agents.base import Agent, AgentTask
    calls, restore = _patch_session()
    # 上限不读真实面板（那台机器此刻可能是 unrestricted=8）：钉死 3，
    # 测的是"act 认这个数"，不是"面板里存着几"。
    real_limit = BASE._flow_limit
    BASE._flow_limit = lambda key, fb: 3
    try:
      try:
        with tmp_home():
            store = FakeSessionStore()
            # 上一任留下的会话（正常记录），历史里已造满 3 次真交接
            store.record("t1", "executor:w9", "old-sid", "m", "new")
            for i in range(3):
                store.record("t1", "executor:w9", f"h{i}", "m", "handoff")
            ag = Agent()
            ag.role = "executor"
            ag.prompt_body = lambda task: "做 w9"
            task = AgentTask(goal="把 f.txt 写出来", cwd=Path("."),
                             write_set=["f.txt"],
                             verify_commands=["test -s f.txt"],
                             session=("t1", "executor:w9"), task_id="t1-w9",
                             topic="t1", workstream="w9")
            # 超预算的是**当前槽位**的会话（h2，最后一次交接出来的那条）：
            # store.get 返回的是最新 id，判预算判的就是它。
            tracker = FakeTracker(over={"h2"})
            r = ag.act(task, store=store, tracker=tracker)
            check("达上限时不再交接", r.handed_off is False, str(r))
            check("达上限报 BLOCKED 且话里带次数与上限",
                  r.blocked and "3" in r.reason and "上限" in r.reason,
                  f"blocked={r.blocked} reason={r.reason!r}")
            check("达上限不起任何新会话", not calls, str(calls))
            # 对照：fresh_note 造出来的新会话（worktree 重建）不算交接次数
            store2 = FakeSessionStore()
            store2.record("t2", "executor:w9", "old-sid", "m", "new")
            store2.record("t2", "executor:w9", "r1", "m", "重建了 worktree，开新一轮")
            store2.record("t2", "executor:w9", "r2", "m", "resumed")
            task2 = AgentTask(goal="x", cwd=Path("."), write_set=["f.txt"],
                              verify_commands=["test -s f.txt"],
                              session=("t2", "executor:w9"), task_id="t2-w9",
                              topic="t2", workstream="w9")
            check("重建/续跑换新不算交接（count==0）",
                  HF.handoff_count(store2, "t2", "executor:w9") == 0,
                  str(store2.history("t2", "executor:w9")))
            r2 = ag.act(task2, store=store2, tracker=FakeTracker(over={"r2"}))
            check("没到上限照常交接", r2.handed_off is True, str(r2))
      finally:
        BASE._flow_limit = real_limit
    finally:
        restore()

def test_summarize_prefers_old_session_self_summary():
    """handoff 是程序不是 agent（用户口径 2026-11-07）：程序给旧会话本人
    发总结指令，它有全程记忆；跑成了就**不再**读会话库、**不再**调内联压缩。
    旧会话没跑成 → 自动退回读库路径，交接照常完成。"""
    import json as _json
    import tempfile
    from unittest import mock
    from agent_stack.agents import handoff as HF

    self_pkg = {"goal": "把 f.txt 写出来", "constraints": ["只能改 f.txt"],
                "done": ["写出 3 行"], "pending": [], "decisions": [],
                "failed_attempts": [], "external_deps": [],
                "next_step": "跑 test -s f.txt", "forbidden": [],
                "evidence": ["本人经历"]}

    class Llm:
        def __init__(self):
            self.n = 0

        def complete_json(self, prompt, **kw):
            self.n += 1
            return {}

    def good_resume(sid, prompt, timeout):
        assert "本人" in prompt  # 指令明确发给旧会话本人
        return _json.dumps(self_pkg)

    def dead_resume(sid, prompt, timeout):
        return None

    work = Path(tempfile.mkdtemp(prefix="handoff-self-"))
    (work / "f.txt").write_text("line1\n", encoding="utf-8")

    with tmp_home(), mock.patch("agent_stack.agents.context.transcript",
                                return_value="user: x") as mk_t:
        llm = Llm()
        pkg = HF.summarize(role="executor", task_id="x3", session_id="s-9",
                           goal="把 f.txt 写出来", constraints=["只能改 f.txt"],
                           write_set=["f.txt"], verify_commands=["test -s f.txt"],
                           cwd=work, llm=llm, resume=good_resume)
        check("旧会话自总结直接成包", pkg.next_step == "跑 test -s f.txt",
              pkg.next_step)
        check("自总结成功时不读库、不调内联压缩",
              mk_t.call_count == 0 and llm.n == 0,
              f"transcript={mk_t.call_count} llm={llm.n}")
        llm2 = Llm()
        pkg2 = HF.summarize(role="executor", task_id="x4", session_id="s-9",
                            goal="把 f.txt 写出来", constraints=["只能改 f.txt"],
                            write_set=["f.txt"], verify_commands=["test -s f.txt"],
                            cwd=work, llm=llm2, resume=dead_resume)
        # 内联压缩路径对无效 JSON 会重试（2 次），且 next_step 由事实层兜底——
        # 它不该等于自总结的值，能交付就行。
        check("旧会话没跑成 → 退回读库+内联压缩，交接照常",
              pkg2 is not None and llm2.n >= 1 and bool(pkg2.next_step),
              f"pkg={pkg2 is not None} llm={llm2.n} next={pkg2.next_step if pkg2 else ''}")
        check("退回路径读了会话库", mk_t.call_count >= 1, str(mk_t.call_count))


def test_context_handoff_only_after_compression() -> None:
    """用户口径：handoff 只因同一会话压缩多次触发；有压缩遥测时单次超窗不换人。"""
    import sqlite3
    import tempfile
    from agent_stack.agents import context as CTX

    base = Path(tempfile.mkdtemp(prefix="handoff-compress-"))
    try:
        db = base / "state.db"
        con = sqlite3.connect(db)
        con.execute("create table sessions(id text, input_tokens int, output_tokens int)")
        con.execute("create table session_model_usage(session_id text, task text)")
        con.execute("insert into sessions values('s-big', 200000, 10)")
        con.execute("insert into sessions values('s-comp', 5000, 10)")
        con.execute("insert into session_model_usage values('s-comp','compression')")
        con.commit()
        con.close()
        t = CTX.ContextTracker(dbs=[db], window=1000, compress_limit=2)
        b_big = t.budget("s-big")
        check("有压缩遥测：超窗但 0 次压缩不交接", not b_big.should_handoff,
              b_big.explain())
        check("压缩计数如实为 0（有遥测时不拿超窗顶替）",
              b_big.compress_count == 0, str(b_big.compress_count))
        b_one = t.budget("s-comp")
        check("压缩 1 次（<limit=2）仍不交接", not b_one.should_handoff,
              b_one.explain())
        con = sqlite3.connect(db)
        con.execute("insert into session_model_usage values('s-comp','compression')")
        con.commit()
        con.close()
        b_two = t.budget("s-comp")
        check("同会话压缩 2 次触发交接",
              b_two.should_handoff and "压缩 2 次" in b_two.explain()
              and b_two.compress_count == 2, b_two.explain())

        db2 = base / "state2.db"
        con = sqlite3.connect(db2)
        con.execute("create table sessions(id text, input_tokens int, output_tokens int)")
        con.execute("insert into sessions values('s-old', 200000, 10)")
        con.commit()
        con.close()
        t2 = CTX.ContextTracker(dbs=[db2], window=1000, compress_limit=2)
        b2 = t2.budget("s-old")
        check("压缩遥测不可用时超窗兜底交接",
              b2.should_handoff and "遥测不可用" in b2.explain(), b2.explain())
    finally:
        shutil.rmtree(base, ignore_errors=True)


def main() -> int:
    test_facts_lists_commands()
    test_summarize_pkg_keeps_verify()
    test_summarize_with_transcript_builds_pkg()
    test_summarize_prefers_old_session_self_summary()
    test_session_fresh_records_new_sid()
    test_act_breaks_rehandoff_loop()
    test_budget_missing_session_does_not_handoff()
    test_act_handoff_cap_blocks_instead_of_looping()
    test_context_handoff_only_after_compression()
    return H.summary()


if __name__ == "__main__":
    raise SystemExit(main())
