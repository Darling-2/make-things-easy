#!/usr/bin/env python3
"""重建 worktree 的那一步，必须同时换掉会话记忆（fix#7），交接包不许自相矛盾（fix#8）。

为什么这两件事住在一个文件里
----------------------------
它们是同一条因果链的两端。2026-11-04 生产实测：

  ① `workstream.run()` 每一轮都调 `make_worktree`，而它是
     `worktree remove --force` + `rmtree` + `worktree add -B` —— 上一轮**没提交**
     的产物从磁盘上消失了；
  ② 但 `agents/session.py` 照旧 `--resume` 上一轮的会话，于是执行者脑子里
     还留着"我已经把 engine.md 写出来了"；
  ③ 那条会话此时已经超限（复用旧记忆必然超限），`act()` 先做一次交接总结，
     转述者读到的是 ②那段记忆，于是交接包的 `done` 写着"创建了
     fragments/engine.md"、`pending` 是空数组、`next_step` 是抄来的收尾协议
     `DONE`；而同一个包的 `key_files` 写着 `sha256=""`、`bytes=0`。

落盘的包（`~/life/handoffs/<handoff>.json`、
`-p3-02.json`）就是长成这样的。接手的人读到的指令是"现在开始执行 DONE"，
而它手上唯一的真相是那句"以实际文件为准"——**系统没做错，只是全靠在赌模型的自觉**。
另外每换一次人还先付一次真模型调用（实测 74–153s），p2 到 08:22 已经转了三圈。

这个文件钉六段：
  [A] 会话层：`fresh` + `fresh_note` → 不续旧会话，新 id 记进同一个槽，
      账本里的"原因"是调用方给的那句（不换人不换原因，出了事查不到是谁开的）。
  [B] 角色层：`act(fresh_reason=…)` 时**不再触发交接**（槽里那条超限会话根本
      没被读），不传时行为一字不变。
  [C] 生产端：workstream/assembly 的第一轮**确实**传了 `fresh_reason`，
      而同一轮内的返工**没有**（返工不重建目录，续记忆是对的）。
  [D] 真实历史从账本回来：上一轮被驳回的 `last_defects` 喂进第一轮任务书——
      它以前只被外部 API 读过一次（给人看），从来没有回流。
  [E] `next_step` 必须是动作：抄来的 `DONE` / `BLOCKED:` 按"没给"处理。
  [F] 事实层与摘要层矛盾时以事实层为准：虚假的"已完成"挪进 evidence，
      要做的事补进 pending 与 next_step；**合法**的包一个字节都不许被改坏。

全程临时目录、打桩 runner，不调模型、不起真会话。
"""

from __future__ import annotations

import ast
import shutil
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from _fixtures import FakeLLM, FakeSessionStore, Harness, same_shape, tmp_home  # noqa: E402
from agent_stack.contracts import Workstream, WorkstreamResult, WorkstreamState  # noqa: E402

H = Harness("重建 worktree 与交接包的一致性")
check = H.check


def _patch_session(out: str = "干活\nDONE"):
    """把 session.run 的三处真实 IO 换成假的，返回 (calls, restore)。

    `latest_session_id` 按真的语义来：它查的是 `started_at >= 本轮开始` 的会话
    行（ports/session.py:210），所以**续上的那条查不到**（它的行早就建了），
    只有新开的会话才回一个新 id。这个区别不是吹毛求疵——账本"同 id 不重复记"
    （ports/session.py:118），要是假的每次都回同一条，历史长度就永远不变，
    "新会话顶进同一个槽"根本测不出来。
    """
    from agent_stack.agents import session as S
    calls: list[list[str]] = []
    state = {"sid": "", "n": 0}

    def fake_runner(cmd, cwd, env, timeout=0, since=None, session_id=""):
        calls.append([str(x) for x in cmd])
        if session_id:
            state["sid"] = ""            # 续会话：不产生新的会话行
        else:
            state["n"] += 1
            state["sid"] = f"sid-{state['n']}"
        return 0, out

    saved = S.latest_session_id
    S.set_runner(fake_runner)
    S.set_llm(FakeLLM(), None)
    S.latest_session_id = lambda since, cwd="": state["sid"]

    def restore():
        S.set_runner(None)
        S.set_llm(None)
        S.latest_session_id = saved

    return calls, restore


class OverTracker:
    """任何会话都判"上下文已超窗口"——就是生产里那条超限会话。"""

    def budget(self, sid):
        from agent_stack.agents.context import Budget
        return Budget(session_id=sid, input_tokens=999999, window=1000,
                      reasons=("上下文已超窗口",))


class FitTracker:
    """反过来：会话宽裕，不该触发交接。"""

    def budget(self, sid):
        from agent_stack.agents.context import Budget
        return Budget(session_id=sid, input_tokens=10, window=1000)


class ReplyLLM:
    """按 `complete_json` 的真接口写：多问一次就多一次真模型调用，要看得见。

    "按真接口写"这件事以前只靠手抄，2026-11-06 抄漏过一次：真接口加了归因参数
    `agent=`，这份没跟上，于是 `TypeError` 被 `summarize` 外面那层为"上游 502"
    写的 except 吞成"摘要为空、一次都没问"，红的是三条不相干的断言。
    现在由 [E0] 的 `same_shape` 对着真函数核，不靠抄得勤。
    """

    def __init__(self, reply: dict):
        self.reply, self.n = reply, 0
        self.asked: list[dict] = []

    def complete_json(self, prompt, *, kind="chat", model="", system="",
                      max_tokens=1500, timeout=180, exclude_family="",
                      agent="", max_score=None, session_id=""):
        self.n += 1
        self.asked.append({"kind": kind, "agent": agent})
        return dict(self.reply)


def _payload(cmd: list[str]) -> str:
    """`-z` 后面那一段就是发给模型的正文。"""
    return cmd[cmd.index("-z") + 1] if "-z" in cmd else " ".join(cmd)


# ── [A] 会话层：fresh 与它的账本原因 ────────────────────────
print("\n[A] 会话层：新会话记进同一个槽，原因由调用方说清")
calls, restore = _patch_session()
try:
    with tmp_home():
        st = FakeSessionStore()
        st.record("t", "explorer:p1", "old-sid", "m", "new")
        from agent_stack.agents import session as S

        S.run("explorer", "接着干", Path("."), session=("t", "explorer:p1"),
              store=st, fresh=True, fresh_note="这一部分重建了 worktree，开新一轮")
        j = " ".join(calls[-1])
        check("[A1] fresh 不 --resume 旧会话", "--resume" not in j, j[:160])
        check("[A1] 新 id 顶进同一个槽", st.get("t", "explorer:p1") == "sid-1",
              st.get("t", "explorer:p1"))
        note = st.history("t", "explorer:p1")[-1]["note"]
        check("[A1] 账本里写的是调用方给的原因，不是笼统的 handoff",
              note == "这一部分重建了 worktree，开新一轮", note)
        check("[A1] 旧 id 仍在历史里（只追加不删）",
              any(h["id"] == "old-sid" for h in st.history("t", "explorer:p1")),
              str(st.history("t", "explorer:p1")))

        S.run("explorer", "接着干", Path("."), session=("t", "explorer:p1"),
              store=st, fresh=True)
        h2 = st.history("t", "explorer:p1")[-1]
        check("[A2] 没给原因时仍然记 handoff（老行为不变）",
              h2["note"] == "handoff" and h2["id"] == "sid-2", str(h2))

        calls.clear()
        S.run("explorer", "接着干", Path("."), session=("t", "explorer:p1"),
              store=st)
        j2 = " ".join(calls[-1])
        check("[A3] 不 fresh 时照常续会话", "--resume" in j2 and "sid-2" in j2,
              j2[:160])
        # 真的 `latest_session_id` 查的是"本轮之后新建的会话行"，续会话查不到
        # → 不写账本。要是这里多出一条，说明有人把老会话当新会话记了，
        # 下一轮 `get` 到的就不是它，交接/续会话的判定会开始漂。
        check("[A3] 续会话不往账本里凭空加一条",
              len(st.history("t", "explorer:p1")) == 3
              and st.get("t", "explorer:p1") == "sid-2",
              str(st.history("t", "explorer:p1"))[-1])
finally:
    restore()


# ── [B] 角色层：fresh_reason 让超限会话不再拖累新一轮 ───────
print("\n[B] 角色层：带 fresh_reason 的一轮不触发交接")
calls, restore = _patch_session()
try:
    with tmp_home() as home:
        from agent_stack.agents.base import Agent, AgentTask

        # 让角色提示词真的读得到，才能数清它被拼了几份
        rp = home / "agent-stack" / "roles"
        rp.mkdir(parents=True, exist_ok=True)
        (rp / "explorer.md").write_text("〔角色标记〕探索者只写报告\n",
                                        encoding="utf-8")

        ag = Agent()
        ag.role = "explorer"
        ag.prompt_body = lambda task: "做 p1"
        task = AgentTask(goal="写出报告", cwd=Path("."), write_set=["r.md"],
                         verify_commands=["test -s r.md"],
                         session=("t", "explorer:p1"), task_id="t-p1",
                         topic="t", workstream="p1")

        stub = ReplyLLM({"goal": "写出报告", "done": ["读了源码"],
                         "pending": ["还没动笔"], "next_step": "写出 r.md 的开头",
                         "decisions": [], "failed_attempts": [],
                         "external_deps": [], "forbidden": ["不许改源码"],
                         "evidence": ["r.md 不存在"]})
        st = FakeSessionStore()
        st.record("t", "explorer:p1", "old-sid", "m", "new")
        with mock.patch("agent_stack.agents.context.transcript",
                        return_value="assistant: 已经写好了\nDONE"):
            r0 = ag.act(task, store=st, tracker=OverTracker(), llm=stub)
        check("[B1] 不带 fresh_reason 时仍然先交接（回归）",
              r0.handed_off is True, str(r0)[:120])

        st2 = FakeSessionStore()
        st2.record("t", "explorer:p1", "old-sid", "m", "new")
        calls.clear()
        r1 = ag.act(task, store=st2, tracker=OverTracker(),
                    fresh_reason="这一部分重建了 worktree，开新一轮")
        pay = _payload(calls[-1])
        check("[B2] 新一轮直接开新会话，不先付一次交接",
              r1.handed_off is False, str(r1)[:120])
        check("[B2] 这条命令里没有 --resume", "--resume" not in " ".join(calls[-1]),
              " ".join(calls[-1])[:160])
        check("[B2] 新会话自带身份，但角色提示词只有一份",
              "〔角色标记〕" in pay and pay.count("〔角色标记〕") == 1, pay[:120])
        check("[B2] 交接材料没有被错拼进来（这不是交接，是新一轮）",
              "你接手的是一段" not in pay, pay[:120])
        check("[B2] 账本里看得见为什么换人",
              st2.history("t", "explorer:p1")[-1]["note"]
              == "这一部分重建了 worktree，开新一轮",
              str(st2.history("t", "explorer:p1")[-1]))

        # 对照组：续会话那一支也必须只有一份（S.run 在续会话时自己不拼）
        st3 = FakeSessionStore()
        st3.record("t", "explorer:p1", "old-sid", "m", "new")
        calls.clear()
        ag.act(task, store=st3, tracker=FitTracker())
        pay3 = _payload(calls[-1])
        check("[B3] 续会话时角色提示词同样只有一份（回归，不是新引入的偏差）",
              pay3.count("〔角色标记〕") == 1, pay3[:120])
        check("[B3] 宽裕的会话不触发交接", calls and "--resume" in " ".join(calls[-1]),
              " ".join(calls[-1])[:160])
finally:
    restore()


# ── [C][D] 生产端：每轮重建目录的那两个入口 ─────────────────
print("\n[C][D] 生产端：重建 worktree 的第一轮换记忆，同一轮内的返工不换")


class FakeAgent:
    """只跑到第一轮就收工：`blocked` 让 run() 立刻返回，测的是入口不是全程。"""

    role = "explorer"

    def __init__(self):
        self.calls: list[tuple] = []

    def act(self, task, *, store=None, log=None, **kw):
        from agent_stack.agents.base import AgentResult
        self.calls.append((task, dict(kw)))
        return AgentResult(rc=0, out="BLOCKED: 桩", blocked=True, reason="桩")


def _mk_topic(tmp: str, name: str, ws: Workstream):
    from agent_stack.store.topic import TopicStore, tag_for
    st = TopicStore(Path(tmp) / "topics")
    st.create(name, "整理报告", tag_for("human"))
    st.save_workstreams(name, [ws])
    return st


tmp = tempfile.mkdtemp()
try:
    from agent_stack.flow import assembly as ASM
    from agent_stack.flow import workstream as WSR

    _real = (WSR.WS.ensure_git, WSR.WS.make_worktree, WSR.agent_for)
    wt = Path(tmp) / "wt"
    wt.mkdir(parents=True, exist_ok=True)
    for mod in (WSR, ASM):
        mod.WS.ensure_git = lambda *a, **k: None
        mod.WS.make_worktree = lambda *a, **k: wt

    ws = Workstream(id="p1", part="第一块", agent="explorer", goal="写 r.md",
                    write_set=["r.md"], verify_commands=["test -s r.md"])
    st = _mk_topic(tmp, "fresh1", ws)
    fake = FakeAgent()
    WSR.agent_for = lambda role: fake
    WSR.run(topic="fresh1", ws=ws, store=st, ws_root=Path(tmp) / "ws",
            log=lambda m: None)
    check("[C1] workstream 第一轮确实传了 fresh_reason",
          len(fake.calls) == 1 and fake.calls[0][1].get("fresh_reason"),
          str([c[1] for c in fake.calls]))

    # [D] 上一轮被驳回的缺陷必须回流到第一轮任务书
    ws2 = Workstream(id="p2", part="第二块", agent="explorer", goal="写 s.md",
                     write_set=["s.md"], verify_commands=["test -s s.md"],
                     last_defects=["缺少 ## 标题", "验证命令没跑过"],
                     evidence="汇总打回：这一段和第一段的接口对不上")
    st2 = _mk_topic(tmp, "fresh2", ws2)
    fake2 = FakeAgent()
    WSR.agent_for = lambda role: fake2
    WSR.run(topic="fresh2", ws=ws2, store=st2, ws_root=Path(tmp) / "ws",
            log=lambda m: None)
    fb = fake2.calls[0][0].feedback
    check("[D1] 上一轮被检查者驳回的缺陷进了第一轮任务书",
          "缺少 ## 标题" in fb and "验证命令没跑过" in fb, fb[:200])
    check("[D1] 汇总打回的意见仍然带着，且排在驳回意见之前",
          fb.startswith("这一段和第一段的接口对不上"), fb[:120])
    check("[D1] 两样东西不互相吞并（各说各的来源）",
          "被检查者驳回" in fb, fb[:200])

    # assembly 同形
    fake3 = FakeAgent()
    ASM.run(topic="fresh2", goal="汇总", store=st2, agent=fake3,
            ws_root=Path(tmp) / "ws",
            results=[WorkstreamResult(id="p1", part="第一块", agent="explorer",
                                      state=WorkstreamState.SUCCEEDED.value,
                                      rounds=1, note="通过")],
            log=lambda m: None)
    check("[C2] 汇总的第一轮同样换记忆（汇总 worktree 也是重建的）",
          bool(fake3.calls) and fake3.calls[0][1].get("fresh_reason"),
          str([c[1] for c in fake3.calls]))
finally:
    # WSR.WS 与 ASM.WS 是同一个模块对象，还原一次两边都回到真实现
    WSR.WS.ensure_git, WSR.WS.make_worktree, WSR.agent_for = _real
    shutil.rmtree(tmp, ignore_errors=True)

# 源码级闸门：fresh_reason 只能出现在"重建目录之后的第一轮"，
# 一轮之内的返工续记忆是对的，把它 fresh 掉等于每次返工都失忆。
_src_w = (ROOT / "src" / "agent_stack" / "flow" / "workstream.py").read_text(
    encoding="utf-8")
_src_a = (ROOT / "src" / "agent_stack" / "flow" / "assembly.py").read_text(
    encoding="utf-8")


def _act_calls(src: str, func: str) -> list[ast.Call]:
    for node in ast.parse(src).body:
        if isinstance(node, (ast.FunctionDef,)) and node.name == func:
            return [n for n in ast.walk(node)
                    if isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute)
                    and n.func.attr == "act"]
    return []


w_run = _act_calls(_src_w, "run")
check("[C3] workstream.run 里两轮 act：只有第一轮 fresh",
      len(w_run) == 2
      and sum(1 for c in w_run if any(k.arg == "fresh_reason" for k in c.keywords))
      == 1
      and min(c.lineno for c in w_run
              if any(k.arg == "fresh_reason" for k in c.keywords))
      == min(c.lineno for c in w_run),
      str([c.lineno for c in w_run]))
check("[C3] 同一轮内的返工（workstream.revise）不换记忆",
      not any(any(k.arg == "fresh_reason" for k in c.keywords)
              for c in _act_calls(_src_w, "revise")),
      str([c.lineno for c in _act_calls(_src_w, "revise")]))
a_run = _act_calls(_src_a, "run")
check("[C3] assembly.run 的第一轮 fresh，且只有这一轮在 run 里 act",
      len(a_run) == 1 and any(k.arg == "fresh_reason" for k in a_run[0].keywords),
      str([(c.lineno, [k.arg for k in c.keywords]) for c in a_run]))
check("[C3] 汇总之内的返工（assembly.revise）不换记忆",
      not any(any(k.arg == "fresh_reason" for k in c.keywords)
              for c in _act_calls(_src_a, "revise")), "")

# `force_session` 是零调用者的死参数，被 fresh_reason 取代；留着它，
# 下一次有人传了它就会以为"能指定会话"，而那条路已经不通。
check("[C4] 死的 force_session 已删除（act 只有一个入口决定续不续）",
      "force_session" not in (ROOT / "src" / "agent_stack" / "agents" / "base.py")
      .read_text(encoding="utf-8"), "")

# ── [E] next_step 必须是动作 ────────────────────────────────
print("\n[E] 交接包的 next_step：收尾协议不是动作")
from agent_stack.agents import handoff as HF  # noqa: E402
from agent_stack.gateways import model as MODEL  # noqa: E402

# [E0] 桩必须接得住真网关的关键字参数。红了不要先去改断言——那说明生产调用点
#      传了这份桩没有的参数，而 `summarize` 会把它当成"上游挂了"静默降级。
same_shape(H, ReplyLLM({}), MODEL, "complete_json")
_e0 = ReplyLLM({"next_step": "跑一次", "goal": "写出 engine.md"})
with tmp_home(), mock.patch("agent_stack.agents.context.transcript",
                            return_value="assistant: 我写好了"):
    HF.summarize(role="explorer", task_id="t-e0", session_id="s-e0",
                 goal="写出 engine.md", constraints=["只能改：fragments/engine.md"],
                 write_set=["fragments/engine.md"], verify_commands=["test -e x"],
                 cwd=Path(tempfile.mkdtemp(prefix="fa-e0-")), llm=_e0)
check("[E0] 交接摘要带归因（agent=handoff，供给排序按角色分账）",
      _e0.asked and all(a["agent"] == "handoff" for a in _e0.asked), str(_e0.asked))

for bad in ("DONE", "done.", "DONE!", "已完成", "无", "BLOCKED: 缺 API key",
            "QUESTION: 要不要合并"):
    check(f"[E1] {bad!r} 判成不是动作", HF._is_action(bad) is False, "")
for good in ("跑 test -s f.txt", "创建 fragments/engine.md，含 ## engine 标题",
             "把第 42 行的 except 改成 except OSError"):
    check(f"[E1] {good!r} 判成动作", HF._is_action(good) is True, "")
check("[E1] 空串不是动作", HF._is_action("") is False, "")


def _summarize(reply: dict, work: Path, write_set: list[str]):
    llm = ReplyLLM(reply)
    with tmp_home(), mock.patch("agent_stack.agents.context.transcript",
                                return_value="assistant: 我写好了\nDONE"):
        pkg = HF.summarize(role="explorer", task_id="t-p3", session_id="s-1",
                           goal="写出 engine.md",
                           constraints=["只能改：fragments/engine.md"],
                           write_set=write_set,
                           verify_commands=["grep -q '^## engine' fragments/engine.md"],
                           cwd=work, llm=llm)
    return pkg, llm


# 生产包 p3-02 的原样复现：转述者把收尾协议抄进了 next_step
_prod_p3 = {
    "goal": "写出 engine.py 的职责、在系统中的位置、改动时的关键风险点",
    "constraints": ["只能改：fragments/engine.md"],
    "done": ["读取并分析了 engine.py 源码（446 行）",
             "创建了 fragments/engine.md 文档并写入了 engine.py 的核心职责"],
    "pending": [],
    "decisions": [{"choice": "创建文档", "reason": "证据足够"}],
    "failed_attempts": [],
    "external_deps": [],
    "next_step": "DONE",
    "forbidden": ["修改 engine.py"],
    "evidence": ["engine.py:1-446"],
}

work = Path(tempfile.mkdtemp(prefix="fresh-handoff-"))
(work / "fragments").mkdir(parents=True, exist_ok=True)
(work / "fragments" / "runner.md").write_text("# runner\n", encoding="utf-8")
try:
    pkg, _ = _summarize(_prod_p3, work, ["fragments/engine.md"])
    check("[E2] 抄来的 DONE 不会成为接手人的下一步",
          pkg.next_step != "DONE" and HF._is_action(pkg.next_step),
          repr(pkg.next_step))
    check("[E2] 下一步直接指向磁盘上真正缺的东西",
          "engine.md" in pkg.next_step and "产出" in pkg.next_step,
          pkg.next_step)
    check("[F1] 虚假的『已完成』不再冒充完成",
          not any("创建了 fragments/engine.md" in d for d in pkg.done),
          str(pkg.done))
    check("[F1] 真读过的证据留在 done 里（不连坐）",
          any("engine.py 源码" in d for d in pkg.done), str(pkg.done))
    check("[F1] 缺的文件被补进 pending（下一个 agent 看得见他要做啥）",
          any("engine.md" in p for p in pkg.pending), str(pkg.pending))
    check("[F1] 矛盾本身进了 evidence：信息不删，只是放回它该在的位置",
          any("代码核对" in e and "engine.md" in e for e in pkg.evidence),
          str(pkg.evidence))
    check("[F1] 修完的包仍然合格（validate 不再判降级）",
          pkg.validate() == [], str(pkg.validate()))
    check("[F1] 渲染给下一个 agent 的正文里，『下一步』是一段真动作",
          "## 下一步（第一个动作）\nDONE" not in pkg.render()
          and HF._is_action(pkg.next_step), pkg.render()[-160:])

    # [F2] 合法包一个字节都不许被改坏
    good = dict(_prod_p3)
    good = {**_prod_p3, "next_step": "把 engine.md 的『风险点』一节补上租约那段",
            "done": ["创建了 fragments/engine.md 文档"],
            "pending": ["补风险点小节"]}
    (work / "fragments" / "engine.md").write_text("## engine\n正文\n",
                                                  encoding="utf-8")
    pkg2, llm2 = _summarize(good, work, ["fragments/engine.md"])
    check("[F2] 文件真在磁盘上时，done 原样保留",
          pkg2.done == ["创建了 fragments/engine.md 文档"], str(pkg2.done))
    check("[F2] 合法的 next_step 原样保留",
          pkg2.next_step == good["next_step"], pkg2.next_step)
    check("[F2] 没有矛盾就不写『代码核对』",
          not any("代码核对" in e for e in pkg2.evidence), str(pkg2.evidence))
    check("[F2] 一次就给出可执行的 next_step，不重试摘要",
          llm2.n == 1, str(llm2.n))

    # [E3] 模型两次都只给 DONE → 走第二次，然后由事实层兜底（不许空转）
    (work / "fragments" / "engine.md").unlink()
    slow = ReplyLLM({**_prod_p3, "next_step": "DONE"})
    with tmp_home(), mock.patch("agent_stack.agents.context.transcript",
                                return_value="assistant: 我写好了\nDONE"):
        pkg3 = HF.summarize(role="explorer", task_id="t-p3", session_id="s-1",
                            goal="写出 engine.md",
                            constraints=["只能改：fragments/engine.md"],
                            write_set=["fragments/engine.md"],
                            verify_commands=["grep -q '^## engine' x"],
                            cwd=work, llm=slow)
    check("[E3] 重试的判据是『拿到能执行的动作』，不是『非空』",
          pkg3.next_step != "DONE" and HF._is_action(pkg3.next_step),
          repr(pkg3.next_step))
    # 「非空就收」和「是动作才收」的差别只有在这里看得见：抄来的 DONE 非空，
    # 一次就收会省掉第二次调用，而下一个 agent 读到的还是"执行 DONE"。
    check("[E3] 没拿到动作时真的又问了一次（不是问一次就认）",
          slow.n == 2, str(slow.n))
    check("[E3] 兜底的下一步仍然说得出做什么（不是『确认现状』这种空话）",
          "engine.md" in pkg3.next_step, pkg3.next_step)

    # [E4] 文件都在、只是摘要给不出动作：兜底那句必须报得出**读哪个文件、
    # 为了什么目标**。这一支和 [E3] 走的是 `_fact_next_step` 的另一个分支，
    # 不钉它，把兜底改成"先确认现状"照样全绿（变异验证时实测过）。
    (work / "fragments" / "engine.md").write_text("## engine\n正文\n",
                                                  encoding="utf-8")
    pkg4 = _summarize(dict(_prod_p3, next_step="BLOCKED: 想不出下一步"),
                      work, ["fragments/engine.md", "fragments/runner.md"])[0]
    check("[E4] 文件齐了也不会把『BLOCKED』当下一步发下去",
          HF._is_action(pkg4.next_step), repr(pkg4.next_step))
    check("[E4] 兜底说得出读哪几个文件",
          "engine.md" in pkg4.next_step and "runner.md" in pkg4.next_step,
          pkg4.next_step)
    check("[E4] 兜底说得出为了哪个目标",
          "写出 engine.md" in pkg4.next_step, pkg4.next_step)
finally:
    shutil.rmtree(work, ignore_errors=True)


print("\n" + "=" * 60)
H.summary()
