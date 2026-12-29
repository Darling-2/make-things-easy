#!/usr/bin/env python3
"""nightly-report.py — 夜间汇总：这一段时间系统到底做了什么。

为什么要有
----------
模型的"阶段小结"写在同一个文件里，但**模型会漏、会美化、会复述文档**。
这里给一份**纯事实**的底稿：合并了哪些任务、失败了几件、检查者各触发多少次、
提交了哪些 commit、有多少件卡在人这边。全部来自当次读到的账本与日志，
不含任何"整体运行良好"这类没有数据支撑的话。

产出追加到 `~/life/reports/nightly-<YYYYMMDD>.md`，并推一条到手机。

用法
----
    nightly-report.py                # 最近 12 小时
    nightly-report.py --hours 24
    nightly-report.py --no-push      # 只写文件
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from agent_stack.ports import exec as PEXEC      # noqa: E402  唯一执行实现
from agent_stack.ports import gitcmd as GITCMD  # noqa: E402  宿主 git 硬化入口
from agent_stack.ports import state as PSTATE    # noqa: E402  唯一状态实现
from agent_stack.ops import engine as EN         # noqa: E402  谁在开车，唯一判定处

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
LIFE = HOME / "life"
TOPICS = HOME / "topics"
REPORTS = LIFE / "reports"
STACK = Path(os.environ.get("AGENT_STACK_ROOT") or Path(__file__).resolve().parent.parent)

OK_STATES = ("succeeded", "done")
BAD_STATES = ("stalled", "failed", "failed_retryable", "blocked")


def _json(path: Path, default):
    return PSTATE.JsonState(path.parent).read(path.name, default)


def _task_in_window(d, tid: str, t: dict, cutoff: float):
    """单个任务若更新时间在窗口内，返回 (row, bucket)；否则 None。

    bucket 为 "good"/"bad"：只有明确成功态进 good，其余（含未知态）都算未成。
    """
    ts = t.get("updated_at") or t.get("created_at") or ""
    try:
        when = datetime.strptime(str(ts)[:19], "%Y-%m-%d %H:%M:%S").timestamp()
    except (ValueError, TypeError):  # noqa: swallow（时间戳坏了就当不在窗口内）
        return None
    if when < cutoff:
        return None
    row = (d.name, tid, str(t.get("goal") or "")[:60],
           str(t.get("state") or "?"))
    bucket = "good" if row[3] in OK_STATES else "bad"
    return row, bucket


def _tasks_since(cutoff: float) -> tuple[list[tuple], list[tuple]]:
    """窗口内更新过的任务：(成功的, 没成的)。"""
    good: list[tuple] = []
    bad: list[tuple] = []
    if not TOPICS.is_dir():
        return good, bad
    for d in sorted(TOPICS.iterdir()):
        if not d.is_dir() or d.is_symlink():
            continue
        led = _json(d / "ledger.json", {}) or {}
        for tid, t in (led.get("tasks") or {}).items():
            if not isinstance(t, dict):
                continue
            hit = _task_in_window(d, tid, t, cutoff)
            if hit is None:
                continue
            row, bucket = hit
            (good if bucket == "good" else bad).append(row)
    return good, bad


def _commits_since(cutoff: float) -> list[str]:
    since = datetime.fromtimestamp(cutoff).strftime("%Y-%m-%d %H:%M")
    try:
        r = GITCMD.run(["log", f"--since={since}",
                        "--oneline", "--no-merges"], cwd=STACK, timeout=15)
    except GITCMD.GitConfigDanger as exc:
        print(f"! {exc}", file=sys.stderr)
        return []
    return [ln.strip() for ln in (r.out or "").splitlines() if ln.strip()]


#: v3（flow）日志里的词。这些不是猜的，是从 `flow/workstream.py` /
#: `flow/runner.py` / `flow/final_review.py` 的 `log(...)` 原文抄出来的。
_SPECS_V3 = [
    ("审查轮", ["审查："]),
    ("验证通过", ["✓", "验证："]),
    ("验证不过", ["✗", "验证："]),
    ("返工后仍不过", ["返工后验证仍不过"]),
    ("冻结区拦截", ["冻结区"]),
    ("越界拦截", ["路径越界"]),
    ("终审跨家族", ["（跨家族）"]),
    ("终审未跨家族", ["终审未跨家族"]),
    ("终审打回", ["终审未通过，打回汇总者"]),
    ("暂停自保", ["暂停自保"]),
    ("转人工", ["转人工"]),
]


def _count_specs(body: str, specs: list[tuple[str, list[str]]]) -> dict[str, int]:
    """按**行**数：一行里同时出现全部词才算一次。

    原来用 `body.count(needle)`，于是"验证通过"数的是整篇日志里
    `"验证：✓"` 这个串出现的次数——对 v2 够用，但 v3 的那一行是
    `"  ✓ w1 验证：…"`，✓ 和"验证："之间夹着工作流 id，拼不出一个固定串。
    """
    lines = body.splitlines()
    return {label: sum(1 for ln in lines if all(s in ln for s in needs))
            for label, needs in specs}


#: 引擎名 → 该引擎日志的词表。**键必须与 `engine.ENGINE_UNITS` 对齐**：
#: 少一个键就是 KeyError（宁可报表崩，也不要崩得看不出来）；对不齐由
#: `tests/unit/test_engine.py` 的静态检查当场拦住。
_SPECS = {"flow": _SPECS_V3}


def _journal_counts(hours: int) -> dict:
    """各引擎的闸门触发次数。数字来自推进器日志原文，不是我编的。

    **两个引擎都读**：只读 v2 的那一份，切到 v3 之后这份底稿会变成一份
    安静的假报表——每个闸门都是 0，而 0 看起来像"这段时间没出过问题"。
    一天里跨过切换点时两边都有真数据，所以分开列、不合并。
    `seen=False` 表示这台机器上这个单元在这段时间里**一行日志都没有**
    （没跑过），报表要写明"没跑过"，不许用 0 冒充"跑了且没问题"。
    """
    out: dict[str, dict] = {}
    for engine, unit in EN.ENGINE_UNITS.items():
        r = PEXEC.run(["journalctl", "--user", "-u", unit.removesuffix(".service"),
                       "--since", f"-{hours}h", "--no-pager"], timeout=40)
        body = r.out or ""
        counts = _count_specs(body, _SPECS[engine])
        out[engine] = {"unit": unit, "counts": counts,
                       "lines": len(body.splitlines()),
                       "seen": bool(body.strip()),
                       "rc": r.rc if hasattr(r, "rc") else 0}
    return out


def _gate_lines(gates: dict, want_engine: str) -> list[str]:
    """把"各引擎闸门计数"排成几行字。

    这一节只服务一个要求：**没跑过不许写成 0**。0 会被读成"跑了且没出问题"，
    而真相可能是这一天里这个引擎一次都没启动。所以：
      · 当前该开车的引擎 → 正常列数字，并在没有日志时明说"没跑过"；
      · 另一个引擎 → 只有真数到东西才列（否则一行"没跑"就够，不占版面）。
    """
    lines: list[str] = []
    for engine, d in gates.items():
        head = f"- {engine}（{d['unit'].removesuffix('.service')}）"
        if not d["seen"]:
            lines.append(head + ("：这段时间**没有日志**（没跑过，不是没问题）"
                                 if engine == want_engine else "：没跑"))
            continue
        hit = {k: v for k, v in d["counts"].items() if v}
        if not hit:
            lines.append(head + f"：{d['lines']} 行日志，闸门一次没触发")
        else:
            lines.append(head + f"：{d['lines']} 行｜" +
                         "｜".join(f"{k} {v}" for k, v in hit.items()))
    return lines


def _rateplan_provider_line(p: dict) -> str | None:
    """单个供应商的「计划 vs 实际」行；没有任何限额则返回 None（噪音过滤）。"""
    plan = p.get("plan") or {}
    if not any(plan.get(k) is not None
               for k in ("rpm", "rpd", "tpm", "tpd")):
        return None
    u = p.get("usage") or {}
    parts = []
    if plan.get("rpm") is not None:
        parts.append(f"rpm {u.get('r60')}/{plan['rpm']}")
    if plan.get("rpd") is not None:
        parts.append(f"rpd {u.get('r_day')}/{plan['rpd']}")
    if plan.get("tpm") is not None:
        parts.append(f"tpm {u.get('t60')}/{plan['tpm']}")
    if plan.get("tpd") is not None:
        parts.append(f"tpd {u.get('t_day')}/{plan['tpd']}")
    s = p.get("state")
    tail = (f" ⚠ {s.get('limit')} 已满，等 {s.get('wait_s')}s"
            if isinstance(s, dict) else "")
    return (f"- {p.get('key')}（截至 {p.get('as_of') or '?'}）："
            + "｜".join(parts) + tail)


def _rateplan_lines() -> list[str]:
    """模型限速计划一页：每家"计划 vs 实际用量" + 本地闸拦截数。

    只列**写了限额**的供应商（计划全是 null 的社区上游没有可对照的数字，
    列出来是噪音）。读不到就明说——同"没跑过不许写成 0"的口径。
    """
    try:
        from agent_stack.gateways.model import rateplan, usage
        st = rateplan.status()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（报表不能因为供给层异常而整份失败）
        return [f"- （rateplan 读不到：{type(exc).__name__}: {exc}）"]
    lines: list[str] = []
    try:
        rows = usage.rows(86400.0)
        blocks = sum(1 for r in rows if r.get("local"))
        lines.append(f"- 本地闸 24h 拦截 {blocks} 次"
                     + ("（每次都省了一次上游调用）" if blocks else ""))
    except Exception:  # noqa: BLE001  # noqa: swallow（账本读不到只少这一行）
        pass
    for p in st.get("providers") or []:
        line = _rateplan_provider_line(p)
        if line is not None:
            lines.append(line)
    return lines


def _task_section(good: list[tuple], bad: list[tuple]) -> list[str]:
    """产出任务清单小节。"""
    lines = [f"### 产出：合并 {len(good)} 个任务，未成 {len(bad)} 个"]
    for topic, tid, goal, state in good[:12]:
        lines.append(f"- ✓ `{topic}/{tid}` {goal}")
    for topic, tid, goal, state in bad[:8]:
        lines.append(f"- ✗ `{topic}/{tid}` [{state}] {goal}")
    if not good and not bad:
        lines.append("- （这段时间没有任何任务）")
    return lines


def _commit_section(commits: list[str]) -> list[str]:
    """提交清单小节。"""
    lines = [f"### 提交 {len(commits)} 个"]
    for c in commits[:12]:
        lines.append(f"- {c}")
    if not commits:
        lines.append("- （没有新提交）")
    return lines


def _backlog_section(cond: dict, human: list, engine: str) -> list[str]:
    """累计/在推/待人工小节。

    这一栏**照账本上有的键原样列**，不在报表里写死"done/fails/trips"：
    v2 那本记的是连续失败与三振，v3 那本记的是轮次/步数/异常和账本现算的
    关题数。写死一份键名，另一本账就会整栏显示 `None`——看起来像"零事故"。
    """
    hide = {"at", "pid", "loop", "stage", "note", "topic"}
    shown = {k: v for k, v in cond.items() if k not in hide and v is not None}
    lines = ["### 累计与积压"]
    lines.append(f"- 自主线（{engine} 那本账）：" +
                 ("｜".join(f"{k} {v}" for k, v in sorted(shown.items()))
                  if shown else "（还没有这本账 = 这个推进器没跑过）"))
    lines.append(f"- 在推/锁定：{cond.get('topic') or '（无）'}")
    lines.append(f"- 待人工：{len(human)} 条")
    for h in human[-3:]:
        lines.append(f"  · {str(h.get('problem') or '')[:70]}")
    return lines


def build(hours: int) -> str:
    now = datetime.now()
    cutoff = time.time() - hours * 3600
    good, bad = _tasks_since(cutoff)
    commits = _commits_since(cutoff)
    gates = _journal_counts(hours)
    eng = EN.resolve()
    cond = _json(EN.state_file(eng["engine"]), {}) or {}
    human = PSTATE.JsonState(LIFE).read_lines("needs-human.jsonl")

    lines = [f"## {now:%H:%M} 系统底稿（最近 {hours} 小时，纯事实）", ""]
    lines.append(f"- 推进器：{eng['engine']}"
                 f"（{eng['unit'].removesuffix('.service')}）"
                 f"{'，正在跑' if eng['running'] else '，未在跑'}")
    if eng["degraded"]:
        lines.append(f"- ⚠ 判定降级：{eng['why']}")

    lines.append("")
    lines.extend(_task_section(good, bad))

    lines.append("")
    lines.append("### 检查者实际触发（从推进器日志数出来的）")
    lines.extend(_gate_lines(gates, eng["engine"]))

    lines.append("")
    lines.append("### 模型限速计划（rateplan，计划 vs 实际）")
    lines.extend(_rateplan_lines())

    lines.append("")
    lines.extend(_commit_section(commits))

    lines.append("")
    lines.extend(_backlog_section(cond, human, eng["engine"]))

    lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=int, default=12)
    ap.add_argument("--no-push", action="store_true")
    a = ap.parse_args()

    body = build(max(1, a.hours))
    REPORTS.mkdir(parents=True, exist_ok=True)
    out = REPORTS / f"nightly-{datetime.now():%Y%m%d}.md"
    header = "" if out.exists() else f"# 夜间报告 {datetime.now():%Y-%m-%d}\n\n"
    with out.open("a", encoding="utf-8") as f:
        f.write(header + body + "\n")
    print(body)
    print(f"\n→ 追加到 {out}")

    if not a.no_push:
        try:
            import notify as NOTIFY
            NOTIFY.send(body[:3000], event=f"nightly:{datetime.now():%Y%m%d%H}",
                        dedupe_h=6)
        except Exception:  # noqa: BLE001  # noqa: swallow（没配平台就只是不推）
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
