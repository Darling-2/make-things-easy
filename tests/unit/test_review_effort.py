#!/usr/bin/env python3
"""评审投入的测量与判浅的编排：`_session_effort` / `_is_shallow` / `inspect`。

为什么单独立一个文件、为什么值得为一段"读 sqlite"的代码写测试：
2026-11-06 的 `feat(v5)` 给终审加了「深度下限」闸门——评审会话调用太少
就判 `shallow`，重派一整条会话，两轮不达标就把 topic 判死。它靠读会话库
来判评审者有没有真干活，而它是**零覆盖**合进 main 的。当天现场：
`flow.json` 里 `ticks:400 done:0 fails:4`，每个 topic 都死在
「终审评审连续两轮不达深度下限」，每次重派烧掉 9–18 分钟墙钟加一整套
免费上游额度。

三个洞各自都是静默的，所以要各自钉一条（合并成一条断言的话，
修好其中一个就能蒙过另外两个）：

  [A] 只读了第一个库就 `break`。评审跑在 `--profile worker`，会话记在
      `profiles/worker/state.db`；主库 `~/.hermes/state.db` 最新一行停在
      2026-11-03，于是 11-06 起**每条**评审都读出全 0 → `shallow` 恒真。
      `ports/session.usage` 的注释警告过同一类失效，这个函数把它重踩了一遍。
  [B] 执行次数按 `tool_name in ('terminal','code_execution')` 数，而库里
      代码执行工具记的是 **`execute_code`**（`code_execution` 是能力清单
      里的名字，不是库里的名字）。跑过代码的评审也被算成 0 次执行。
  [C] 「量不到」被当成「很浅」。库里查不到这条会话时，不合格的是测量，
      不是评审者——拿它当证据去重派一整条会话，就是把测量故障记在人头上。

测量修好了还要看**编排**（[G]，直接跑 `inspect()`，`act` 用桩回放）：
浅评审重派只换了 `res`、没换 `obj`，于是花两条会话的钱交回第一条那份判断；
而 `verdict=error`（上游炸了）也会被拉去查深度、再重派一遍——那是
`_infra_gate` 该管的活。两条都各钉一条断言，各自反向验过会红。

全程临时目录、临时库，不调模型、不碰真实 `~/.hermes`。
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "src"))

_ok = 0
_bad: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")


def _mkdb(path: Path, rows: list[tuple]) -> None:
    """建一个够用的会话库。`rows` = [(会话 id, tool_call_count, out_tok,
    [tool_name…])]，只建 `_session_effort` 真读的两张表、三列。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute("create table sessions (id text primary key,"
                " tool_call_count integer, output_tokens integer)")
    con.execute("create table messages (session_id text, tool_name text)")
    for sid, tc, ot, tools in rows:
        con.execute("insert into sessions values (?,?,?)", (sid, tc, ot))
        for t in tools:
            con.execute("insert into messages values (?,?)", (sid, t))
    con.commit()
    con.close()


tmp = Path(tempfile.mkdtemp(prefix="effort-"))
os.environ["AGENT_STACK_HOME"] = str(tmp)
try:
    from agent_stack.agents.checker import _is_shallow, _session_effort
    from agent_stack.core import capabilities as CAP

    D = CAP.REVIEW_DEPTH
    print(f"\n[A] 会话记在 profile 库里——不许读完主库就收工"
          f"（下限现值 {D}）")
    # 主库：停在"上一次"的旧会话（真实机床上 11-06 之后主库就没有新行）
    _mkdb(tmp / ".hermes" / "state.db",
          [("s_old_main", 40, 9000, ["terminal"] * 40)])
    # worker 库：今天的评审。tool_calls=16 达标、执行 3 次达标、输出达标。
    _mkdb(tmp / ".hermes" / "profiles" / "worker" / "state.db", [
        ("s_review_ok", 16, 5000,
         ["read_file", "terminal", "execute_code", "execute_code"]),
        # 只读调查、一次命令都没跑：调用数够、执行数不够（min_exec 的靶子）
        ("s_review_noexec", 20, 6000, ["read_file", "search_files"]),
        # 差一次工具调用（下界的反向）
        ("s_review_thin", int(D["min_tool_calls"]) - 1, 9000,
         ["terminal"] * 5),
        # 输出 token 差一点
        ("s_review_short", int(D["min_tool_calls"]),
         int(D["min_output_tokens"]) - 1, ["terminal"] * 5),
    ])

    e = _session_effort("s_review_ok")
    check("profile 库里的会话查得到（found=True）", e.get("found") is True,
          str(e))
    check("tool_calls / output_tokens 取自所属 profile 库，不是主库的旧值",
          e["tool_calls"] == 16 and e["output_tokens"] == 5000, str(e))

    print("\n[B] 执行次数按库里真实记录的 tool_name 数")
    check("terminal 与 execute_code 都算一次执行",
          _session_effort("s_review_ok")["executions"] == 3,
          str(_session_effort("s_review_ok")))
    check("只读工具（read_file/search_files）不算执行",
          _session_effort("s_review_noexec")["executions"] == 0,
          str(_session_effort("s_review_noexec")))

    print("\n[C] 遍历不许过拟合：主库里的会话同样要查得到")
    m = _session_effort("s_old_main")
    check("主库命中时也在主库返回（不是只认 profile 库）",
          m.get("found") is True and m["executions"] == 40, str(m))

    print("\n[D] 判浅只在下限真不达标时发生")
    logged: list[str] = []
    check("全达标 → 不判浅", _is_shallow(_session_effort("s_review_ok"),
                                         logged.append) is False,
          str(_session_effort("s_review_ok")))
    check("执行次数低于 min_exec → 判浅",
          _is_shallow(_session_effort("s_review_noexec"), logged.append),
          str(_session_effort("s_review_noexec")))
    check("工具调用差 1 次就判浅（下界不是大概）",
          _is_shallow(_session_effort("s_review_thin"), logged.append),
          str(_session_effort("s_review_thin")))
    check("输出 token 差 1 就判浅",
          _is_shallow(_session_effort("s_review_short"), logged.append),
          str(_session_effort("s_review_short")))

    print("\n[E] 量不到 ≠ 很浅（这是把交付线卡死的那一条）")
    missing = _session_effort("20261106_000000_absent")
    check("哪个库里都没有 → found=False，且不许伪装成测到了 0",
          missing.get("found") is False
          and missing["tool_calls"] == 0, str(missing))
    logged.clear()
    check("found=False 一律不判浅（判浅要重派一整条会话）",
          _is_shallow(missing, logged.append) is False, str(missing))
    check("不判浅要把原因打出来，不许静默放行",
          any("不可核" in x for x in logged), str(logged))
    check("空会话号同样不算浅", _is_shallow(_session_effort(""),
                                           lambda m: None) is False)

    print("\n[F] 库坏了 / schema 不合不许把主循环带倒")
    bad = tmp / ".hermes" / "profiles" / "broken" / "state.db"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_bytes(b"this is not a sqlite file")
    check("遇到非 sqlite 文件：跳过它，仍然找到别的库里的会话",
          _session_effort("s_review_ok").get("found") is True,
          str(_session_effort("s_review_ok")))
    empty = tmp / ".hermes" / "profiles" / "nope" / "state.db"
    _mkdb(empty, [])
    check("空表库不抛异常，返回 found=False",
          _session_effort("s_review_ok").get("found") is True
          and _session_effort("ghost", ).get("found") is False)

    # ── [G] 判浅之后的编排 ─────────────────────────────────
    # [A]–[F] 测的是"读得准不准"，这一段测"读准了之后做了什么"。
    # 现场的第二条洞：浅评审重派只换了 `res`（effort / 会话号），
    # `obj` 还是**上一条**会话答的——花了两次会话的钱，交回流程层的仍是
    # 第一次那份判断。测量修好而编排没修好，这条会红。
    print("\n[G] 重派必须换新裁决；不该重派的一条都不许多烧")
    from agent_stack.agents.base import AgentResult, AgentTask
    from agent_stack.agents.checker import Checker

    def _res(sid: str, obj, model: str = "aud-1") -> AgentResult:
        """`obj` 是 dict = 模型答对了格式；是 str = 原样当它的输出（测解析失败）。"""
        return AgentResult(rc=0, out=obj if isinstance(obj, str)
                           else json.dumps(obj),
                           model=model, session_id=sid)

    def _inspect(results: list[AgentResult], log: list[str]):
        """把 act 换成按脚本回放的桩，跑一次 `inspect`，返回 (裁决, 派单次数)。"""
        calls: list[str] = []
        queue = list(results)

        def fake_act(self, task, **kw):
            # 队列空了还被叫起来 = 多派了一条会话。不抛 IndexError，改成回一条
            # "达标且通过"的桩：让断言以"派了几次"的红字失败，说清是谁多烧的。
            if queue:
                calls.append(str(kw.get("fresh_reason") or ""))
                return queue.pop(0)
            calls.append("EXTRA")
            return _res(D_OK, {"verdict": "accept", "reasons": ["多派的那条"]})

        ck = Checker(gate="final_review", log=log.append)
        ck.act = fake_act.__get__(ck)          # 实例属性遮蔽类方法，不起真会话
        # cwd 指到不存在的目录：`_snapshot_workspace` 返回 None，
        # 于是这一轮既不 clone 也不 cp——测的是编排，不是隔离。
        v, _raw = ck.inspect(AgentTask(goal="g", cwd=tmp / "no-such-ws"))
        return v, calls

    D_THIN, D_OK = "s_review_thin", "s_review_ok"
    log: list[str] = []
    v, calls = _inspect(
        [_res(D_THIN, {"verdict": "revise", "reasons": ["第一遍的说法"]}),
         _res(D_OK, {"verdict": "accept", "reasons": ["第二遍的说法"]},
              model="aud-2")], log)
    check("浅评审确实重派了一次", len(calls) == 2, str(calls))
    check("重派要把新会话的原因写进 fresh_reason",
          "shallow" in (calls[1] or ""), str(calls))
    check("交回流程层的是**重派后**那份裁决（不是第一条的 revise）",
          v.verdict == "accept", v.verdict)
    check("盖章的 effort 也来自重派后的会话",
          v.effort.get("tool_calls") == 16, str(v.effort))
    check("重派到位后不再判浅（这一轮照常算数）",
          v.shallow is False, str(v.shallow))

    log.clear()
    v, calls = _inspect(
        [_res(D_THIN, {"verdict": "revise", "reasons": ["a"]}),
         _res(D_THIN, {"verdict": "revise", "reasons": ["b"]})], log)
    check("两轮都浅 → 只重派一次就上交（不再烧第三条）",
          len(calls) == 2 and v.shallow is True, f"{calls} {v.shallow}")
    check("上交的裁决里写着'两次都不达标、本结论不可信'",
          any("shallow_review" in r for r in v.reasons), str(v.reasons))

    log.clear()
    v, calls = _inspect([_res("20261106_000000_absent",
                              {"verdict": "accept", "reasons": ["ok"]})], log)
    check("库里查不到这条会话 → 不判浅，因而**一条都不许多烧**",
          len(calls) == 1 and v.shallow is False, f"{calls} {v.shallow}")
    check("不判浅要说出声（日志里有'不可核'）",
          any("不可核" in x for x in log), str(log))

    log.clear()
    v, calls = _inspect([_res(D_THIN, {"verdict": "error",
                                       "reasons": ["上游炸了"]})], log)
    check("没判成（verdict=error）时不查深度：infra 故障交给 _infra_gate",
          len(calls) == 1 and v.shallow is False, f"{calls} {v.shallow}")
    check("error 仍然如实标成 infra，不伪装成'判了不合格'",
          v.verdict == "error" and v.infra is True, f"{v.verdict} {v.infra}")

    log.clear()
    v, calls = _inspect(
        [_res("ghost2",
              "not json <audio controls src='https://x/y.mp3'></audio>")], log)
    check("解析不出 JSON → 记原文开头，不许静默变成'0 条缺陷'",
          any("未产出可解析 JSON" in x and "audio" in x for x in log),
          str(log))
    check("解析失败按 error 上交（不为它重派，也就不多烧一条会话）",
          v.verdict == "error" and len(calls) == 1, f"{v.verdict} {calls}")
finally:
    os.environ.pop("AGENT_STACK_HOME", None)
    import shutil
    shutil.rmtree(tmp, ignore_errors=True)

print("\n" + "=" * 60)
print(f"通过 {_ok} / 失败 {len(_bad)}")
if _bad:
    print("失败项：" + "、".join(_bad))
    sys.exit(1)
print("全部通过")
