#!/usr/bin/env python3
"""daily_review.py — 每日审核：改了什么、系统受不受影响、要不要回滚。

和"代码审查"的区别
------------------
代码审查看**写得好不好**（风格、边界、重复实现）。这里看**系统有没有因为
这些改动变坏**——证据全部是测出来的：canary 8 项端到端、多智能体不变量、
测试通过数、失败单元、内存/负载/温度、上游成功率。

模型只负责"这些证据说明什么"，**不给它工具**。它看不到源码之外的任何东西，
也就没法靠"我觉得"下判断。

为什么不做自动回滚
------------------
回滚的代价不对称：漏回滚一次是"多跑一天有问题的版本"，误回滚一次是
"把当天所有正确改动一起丢掉"。所以默认只**给命令**，由人决定。
要自动回滚就显式加 --auto-revert（且只在 system_impact=worse 且
有 commit 被判定 harmful 时才动手）。

用法
----
    python3 scripts/daily_review.py run [--hours 24] [--dry-run] [--auto-revert]
    python3 scripts/daily_review.py show [YYYY-MM-DD]
    python3 scripts/daily_review.py status
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

# 直接 `python3 scripts/daily_review.py` 时不会自动带 PYTHONPATH=src：引导必须
# 在任何 agent_stack import 之前（entrypoint-check 锁顺序）。
_HERE = Path(__file__).resolve().parent
for _p in (str(_HERE.parent / "src"), str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from agent_stack.ports import exec as PEXEC  # noqa: E402  唯一执行实现
from agent_stack.ports import gitcmd as GITCMD  # 宿主 git 硬化入口
from agent_stack.ports import process as PPROC  # 跨平台负载读数
from agent_stack.ports import state as PSTATE  # 账本经 StatePort 读
from agent_stack.flow.engine_router import QUAD_ENGINE  # 引擎事实源
from agent_stack.core import token_budget as _TB

# 路径唯一推导 runtime.paths（旧版 Path.home() 冻结不认
# AGENT_STACK_HOME，隔离时读真 ~/topics、~/.hermes）。
from agent_stack.runtime.paths import config_file as _config_file
from agent_stack.runtime.paths import hermes_dir as _hermes_dir
from agent_stack.runtime.paths import home as _paths_home
from agent_stack.runtime.paths import life_dir as _life_dir
from agent_stack.runtime.paths import stack_root as _stack_root
from agent_stack.runtime.paths import topics_dir as _topics_dir

HOME = _paths_home()
STACK = _stack_root()
LIFE = _life_dir()
REPORTS = LIFE / "reports"
STATE = REPORTS / ".last.json"
FROZEN = _config_file("frozen.json")
TOPICS = _topics_dir()

sys.path.insert(0, str(STACK / "scripts"))
sys.path.insert(0, str(STACK / "src"))


def sh(*args: str, cwd: Path | None = None, timeout: int = 60) -> str:
    """走 ExecPort（唯一执行实现）。"""
    return PEXEC.run(list(args), cwd=cwd or STACK, timeout=timeout).out


def _gitrun(args: list[str], cwd=None, timeout=None, **kw):  # noqa: dup（各脚本独立入口共用同一容错口径；共享落点应是 gitcmd 的容错变体，src 不在本批文件面，下沉后删此副本）
    """宿主 git 唯一入口（ports/gitcmd 硬化）。STACK 是 agent 可写仓库，
    预置 hooksPath/fsmonitor/filter 不能借控制面之手执行。危险配置
    拒绝转成 rc=127 的普通失败，调用方原有 rc 判定/回滚口径不变，
    拒绝理由打到 stderr 留痕，不静默。"""
    try:
        return GITCMD.run(args, cwd=cwd, timeout=timeout, **kw)
    except GITCMD.GitConfigDanger as exc:
        print(f"! {exc}", file=sys.stderr)
        return PEXEC.ExecResult(127, "", str(exc))


def _git_sh(*args: str, timeout: int = 60) -> str:
    """git 的 sh 形态，走 gitcmd 硬化；失败/被拒返回空串（历史语义）。"""
    return _gitrun(list(args), cwd=STACK, timeout=timeout).out


# ── 证据收集（全部确定性，不调模型）──────────────────────────
def commits(since: str) -> list[dict]:
    """窗口内的提交。用 \\x1f 分隔字段、空行分隔提交。"""
    raw = _git_sh("log", f"--since={since}",
             "--pretty=format:%h\x1f%an\x1f%ad\x1f%s", "--date=format:%m-%d %H:%M",
             "--name-only")
    out, cur = [], None
    for line in raw.splitlines():
        if "\x1f" in line:
            if cur:
                out.append(cur)
            h, an, ad, subj = line.split("\x1f", 3)
            cur = {"sha": h, "author": an, "at": ad, "subject": subj, "files": []}
        elif line.strip() and cur is not None:
            cur["files"].append(line.strip())
    if cur:
        out.append(cur)
    return out


def frozen_patterns() -> list[str]:
    try:
        return [str(x) for x in
                (json.loads(FROZEN.read_text(encoding="utf-8")) or {}).get("frozen") or []]
    except Exception:  # noqa: BLE001  # noqa: swallow（冻结模式清单读不到返回空清单，日报不误报冻结命中）
        return []


def frozen_touched(files: list[str], pats: list[str]) -> list[str]:
    hits = []
    for f in files:
        rel = f.lstrip("./")
        for p in pats:
            if fnmatch.fnmatch(rel, p) or rel == p:
                hits.append(rel)
                break
    return hits


def life_activity(since_ts: float) -> dict:
    """自主线窗口内的落地与尝试。"""
    try:
        st = json.loads((LIFE / "state.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001  # noqa: swallow（life state读不到返回空活动，日报自主线区块留空）
        return {"integrated": [], "attempts": []}
    integ, att = [], []
    for x in st.get("integrated") or []:
        try:
            if datetime.strptime(str(x.get("at"))[:19], "%Y-%m-%d %H:%M:%S").timestamp() >= since_ts:
                integ.append(x)
        except Exception:  # noqa: BLE001  # noqa: swallow（老记录可能缺 at 字段；缺时间就无法判断在不在窗口内，跳过这条不影响其余）
            continue
    for x in st.get("attempts") or []:
        try:
            if datetime.strptime(str(x.get("at"))[:19], "%Y-%m-%d %H:%M:%S").timestamp() >= since_ts:
                att.append(x)
        except Exception:  # noqa: BLE001  # noqa: swallow（缺 at 的老尝试记录排不进时间窗口：日报的尝试数少计这一条，其余照常）
            continue
    return {"integrated": integ, "attempts": att}


def _quad_node_activity(topic: str, node: Path, since_ts: float) -> dict | None:
    try:
        unit = PSTATE.JsonState(node).read("unit.json")
        rows = PSTATE.JsonState(node).read_lines("events.jsonl")
    except Exception:  # noqa: BLE001  # noqa: swallow（单节点坏文件跳过，其余仍统计）
        return None
    last_ts = None
    for row in reversed(rows):
        try:
            last_ts = datetime.strptime(
                str(row.get("ts") or "")[:19],
                "%Y-%m-%d %H:%M:%S").timestamp()
            break
        except Exception:  # noqa: BLE001  # noqa: swallow（坏时间行继续找更早一行）
            continue
    if last_ts is None or last_ts < since_ts:
        return None
    return {
        "topic": topic,
        "task": str(unit.get("unit_id") or node.name),
        "state": str(unit.get("phase") or ""),
        "goal": str(unit.get("goal") or "")[:80],
    }


def _quad_topic_activity(d: Path, since_ts: float) -> list[dict]:
    nodes = d / "nodes"
    out: list[dict] = []
    for node in sorted(nodes.iterdir()) if nodes.is_dir() else []:
        if not node.is_dir():
            continue
        item = _quad_node_activity(d.name, node, since_ts)
        if item is not None:
            out.append(item)
    return out


def _ledger_topic_activity(d: Path, since_ts: float) -> list[dict]:
    led = d / "ledger.json"
    if not led.is_file():
        return []
    try:
        tasks = (json.loads(led.read_text(encoding="utf-8")) or {}).get("tasks") or {}
    except Exception:  # noqa: BLE001  # noqa: swallow（账本损坏/正在被写就跳过这个 topic：日报宁可少一行，不该整份生成失败）
        return []
    out: list[dict] = []
    for tid, v in tasks.items():
        try:
            ts = datetime.strptime(str(v.get("updated_at"))[:19],
                                   "%Y-%m-%d %H:%M:%S").timestamp()
        except Exception:  # noqa: BLE001  # noqa: swallow（updated_at 格式异常就跳过这条任务；它只用于筛选窗口，不该让整个 topic 统计失败）
            continue
        if ts >= since_ts:
            out.append({"topic": d.name, "task": tid, "state": v.get("state"),
                        "goal": str(v.get("goal") or "")[:80]})
    return out


def topics_activity(since_ts: float) -> list[dict]:
    out: list[dict] = []
    for d in sorted(TOPICS.iterdir()) if TOPICS.is_dir() else []:
        if not d.is_dir():
            continue
        try:
            meta = PSTATE.JsonState(d).read("meta.json")
        except Exception:  # noqa: BLE001  # noqa: swallow（meta 读不到按 legacy 口径继续）
            meta = None
        if str((meta or {}).get("engine_version") or "") == QUAD_ENGINE:
            # Quad topic 没有 ledger.json：活动来自各节点 events.jsonl 的
            # 最后一条时间戳，不能因为没有旧账本就整题消失。
            out.extend(_quad_topic_activity(d, since_ts))
        else:
            out.extend(_ledger_topic_activity(d, since_ts))
    return out


def _retry_flaky_canary(canary, rows: list[dict]) -> list[str]:
    flaky: list[str] = []
    bad = [r for r in rows if not r["ok"]]
    if not bad:
        return flaky
    specs = {t[0]: t for t in canary.tasks()}
    for r in bad:
        t = specs.get(r["id"])
        if not t:
            continue
        try:
            rr = PEXEC.run(t[2], shell=True, capture_output=True,
                           text=True, timeout=t[3], cwd=str(STACK))
            if rr.returncode == 0:
                r["ok"] = True
                r["tail"] = "首次失败，重跑通过（判为抖动）"
                flaky.append(r["id"])
        except Exception:  # noqa: BLE001  # noqa: swallow（抖动重跑本身失败就保留首次的失败结论；不覆盖原判定，也不中断 canary）
            pass
    return flaky


def _canary_health() -> tuple[dict, str]:
    try:
        import canary
        rows = canary.run()
        # **单次失败不足以判定退化**：canary 里有几项依赖当时的系统状态
        # （内存/负载/端口占用）。2026-10-31 18:48 实测：invariants 在
        # 一次运行里失败，30 秒后单独跑 100/0 全过。不重跑就会把抖动
        # 报成"退化"，而假警报比漏报更伤——报告没人信了。
        flaky = _retry_flaky_canary(canary, rows)
        ok, why = canary.check(rows)
        info = {
            "passed": sum(1 for r in rows if r["ok"]), "total": len(rows),
            "regressed": not ok, "why": why, "flaky": flaky,
            "fails": [r["id"] for r in rows if not r["ok"]],
            # 带上失败项的尾部输出：只写 id 的话，事后完全没法
            # 判断是"真坏了"还是"当时机器忙"（18:48 就吃过这个亏）。
            "fails_detail": [f"{r['id']}（rc={r['rc']}）：{r['tail'][:80]}"
                             for r in rows if not r["ok"]],
        }
        core = next((r for r in rows if r["id"] == "core"), None)
        m = re.search(r"通过 (\d+) / 失败 (\d+)", core["tail"]) if core else None
        test_core = (f"{m.group(1)}/{int(m.group(1)) + int(m.group(2))}"
                     if m else "?")
        return info, test_core
    except Exception as exc:  # noqa: BLE001
        return ({"passed": -1, "total": 8, "regressed": False,
                 "why": f"canary 跑不起来：{type(exc).__name__}: {exc}",
                 "fails": []}, "?")


def health() -> dict:
    """系统现状：canary 8 项 + 失败单元 + 资源。"""
    h: dict = {}
    h["canary"], h["test_core"] = _canary_health()
    # S3b：失败单元走统一服务层；总线/后端问不到时标 unknown，
    # 不把"没问到"渲染成"无失败单元"。
    h["failed_units_unknown"] = False
    try:
        from agent_stack.ops import services
        if services.has_bus():
            h["failed_units"] = list(services.failed_units() or [])
        else:
            h["failed_units"] = []
            h["failed_units_unknown"] = True
    except Exception:  # noqa: BLE001  # noqa: swallow（服务层异常：未知）
        h["failed_units"] = []
        h["failed_units_unknown"] = True
    try:
        from agent_stack.runtime.platform_resources import memory_status
        reading = memory_status()
        h["mem_available_mb"] = int(reading) if reading.known else -1
    except Exception:  # noqa: BLE001  # noqa: swallow（内存遥测读不出记 -1：下游按未知展示而不是 0）
        h["mem_available_mb"] = -1
    la = PPROC.loadavg()
    h["load"] = [round(x, 2) for x in la] if la else []
    try:
        tz = next(Path("/sys/class/thermal").glob("thermal_zone*/temp"))
        h["temp_c"] = round(int(tz.read_text().strip()) / 1000, 1)
    except Exception:  # noqa: BLE001  # noqa: swallow（热区温度读不到记-1，日报健康区块显形为未知）
        h["temp_c"] = -1
    du = sh("df", "-h", "/")
    m = re.search(r"(\d+)%", du.splitlines()[-1]) if du else None
    h["disk_used_pct"] = int(m.group(1)) if m else -1
    return h


def collect(hours: int) -> dict:
    now = datetime.now()
    since_ts = (now - timedelta(hours=hours)).timestamp()
    since = (now - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    cs = commits(since)
    pats = frozen_patterns()
    # 冻结区只在**自主角色**改动时才是问题：人（operator/builder）改冻结文件是正常的，
    # 自主循环（life/pipe）改才是越权——那正是 frozen.json 要防的事。
    AUTONOMOUS = {"life", "pipe", "builder"}
    # 自主控制面自己的提交格式是 `pipe: <目标>`；带 conventional 前缀
    # （fix:/feat:/test:/chore:/docs:）的是人或助手改的。两者共用 pipe 这个
    # author，不加这条区分就会把人工改动报成"自主越权改冻结区"——
    # 2026-10-31 首跑就因此把当天 4 个人工提交判成越权，结论直接是 worse。
    CONVENTIONAL = re.compile(r"^(fix|feat|test|chore|docs|refactor|perf|style)"
                              r"(\([^)]*\))?!?:\s")
    for c in cs:
        hit = frozen_touched(c["files"], pats)
        c["frozen"] = hit
        c["manual"] = bool(CONVENTIONAL.match(c["subject"] or ""))
        c["frozen_by_auto"] = (bool(hit) and c["author"] in AUTONOMOUS
                               and not c["manual"])
        c["nfiles"] = len(c["files"])
        c["files"] = c["files"][:8]
    prev = {}
    if STATE.is_file():
        try:
            prev = json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001  # noqa: swallow（日报上次状态读坏按无上次处理，本次全量重新汇总）
            prev = {}
    return {"window_hours": hours, "since": since, "at": now.strftime("%Y-%m-%d %H:%M:%S"),
            "commits": cs, "life": life_activity(since_ts),
            "topics": topics_activity(since_ts), "health": health(), "prev": prev}


# ── 判定（跨家族，不给工具）─────────────────────────────────
JUDGE_SCHEMA = """只输出 JSON：
{"system_impact":"better|neutral|worse",
 "summary":"一句话说清今天这套系统是变好了、没变、还是变差了",
 "verdicts":[{"target":"<commit sha 或 attempt id>","impact":"good|neutral|harmful",
              "why":"证据里哪一条支持这个判断","action":"keep|watch|revert"}],
 "risks":["值得盯的风险，没有就空数组"],
 "tomorrow":["能直接派给执行者的活：改哪个文件、怎么验证"]}

tomorrow 里每一条必须是**能直接派给执行者的任务**（写清改哪个文件、验证命令是什么），
不要写「关注」「盯」「观察」这类没法执行的句子。没有就空数组。"""


def judge(ev: dict) -> dict:
    """让另一个家族的模型只看证据下判断。失败返回 {}，不阻断报告。

    2026-11-01：选人交给 `ops.checker.choose_auditor(gate="final")`。
    原来这里是 `complete_json(kind="review")`——不排除任何家族，也不记录
    到底是谁判的。每日复盘是**唯一会给出"今天这套系统变差了"这种结论**的地方，
    用实现者同家族的模型来判，等于让它给自己打分；而报告里连模型名都没有，
    事后没法复核。
    """
    from agent_stack import llm  # 唯一模型入口
    from agent_stack.ops import checker as CK

    slim = {
        "窗口": f"最近 {ev['window_hours']} 小时",
        # 用 get 而不是 c[k]：`commits()` 以后多/少一个字段不该让整份日报崩掉。
        # 实测：字段集合改过一次，`manual` 缺失时这里直接 KeyError，
        # 报告生成不出来，而"日报没出来"本身没人会立刻发现。
        "提交": [{k: c.get(k) for k in ("sha", "author", "at", "subject", "nfiles",
                                        "frozen", "frozen_by_auto", "manual")}
                 for c in ev["commits"]][:40],
        "自主线落地": [{"at": x.get("at"), "commit": x.get("commit"),
                        "files": x.get("files"), "problem": str(x.get("problem"))[:70]}
                       for x in ev["life"]["integrated"]][:10],
        "自主线尝试": [{"at": x.get("at"), "verdict": x.get("verdict"),
                        "problem": str(x.get("problem"))[:60]}
                       for x in ev["life"]["attempts"]][:15],
        "topic 任务": ev["topics"][:15],
        "系统现状": ev["health"],
        "上一次审核": ev.get("prev") or {},
    }
    prompt = (
        "## 你的角色\n"
        "你是这套多智能体系统的**每日审核者**。不是代码审查——你不看代码写得好不好，"
        "你判断的是：**这些改动让系统变好了、没变、还是变差了**。\n"
        "你没有工具，下面的证据就是全部材料。不要臆测证据之外的事。\n\n"
        "## 判定口径\n"
        "- 看 canary 是否退化、失败单元是否新增、测试通过数是否下降、内存/负载是否异常；\n"
        "- 看改动是否触碰冻结区（frozen 非空 = 严重问题）；\n"
        "- 看自主线的尝试里 error/reject 占比是否异常升高；\n"
        "- 一条改动**没有证据表明它有害**时，判 neutral，不要为了显得严格而判 harmful。\n"
        "- 本仓库的测试命令是 `python3 tests/test-core.py` / `python3 tests/invariants-*.py`，"
        "**没有 pytest**，不要编 `pytest --xxx` 这类不存在的参数。\n"
        "- `frozen` 非空只说明改到了冻结文件；**`frozen_by_auto=true` 才是越权**"
        "（自主角色改的）。`manual=true` 表示带 conventional 提交前缀的人工改动，"
        "改冻结文件是正常的。\n"
        "- `config/frozen.json` 是**设计上的冻结**（自主循环不许改），不是"
        "\"临时冻结待解冻\"。不要建议\"解冻\"，那是把护栏当成 bug。\n\n"
        f"## 证据\n{json.dumps(slim, ensure_ascii=False, indent=1)[:4500]}\n\n"
        "## 输出格式（下面是一个**填好的例子**，照这个填，不要照抄字段说明）\n"
        '{"system_impact":"neutral","summary":"今天 21 个提交都是修复类，'
        'canary 8/8 无退化，测试通过数持平","verdicts":[{"target":"abc1234",'
        '"impact":"good","why":"修掉了沙箱套娃，canary 仍 8/8",'
        '"action":"keep"}],"risks":[],"tomorrow":["盯 arch 任务的产物质量"]}\n\n'
        + JUDGE_SCHEMA
    )
    OK = ("better", "neutral", "worse")
    # 每日复盘没有"生产者"——它审的是整个系统，所以只能按档位挑（rank ≥ 44）。
    pick = CK.choose_auditor("", gate="final")
    pin = {"model": pick["model"]} if pick["model"] else {}
    try:
        d = llm.complete_json(prompt, kind="review", agent="daily_review",
                              timeout=180, max_tokens=_TB.JUDGE_TOKENS,
                              **pin)
        # **必须校验语义，不能只看有没有这个键**：实测弱模型会把 schema 原样
        # 抄回来（"system_impact":"better|neutral|worse"），键存在、值是枚举字面量。
        # 不校验的话报告会写着"影响：better|neutral|worse"，等于没有判定。
        if isinstance(d, dict) and d.get("system_impact") not in OK:
            d = llm.complete_json(
                prompt + "\n\n**你上一版只是把模板抄回来了。**这次必须填真实值："
                         "system_impact 只能是 better / neutral / worse 三者之一，"
                         "不要出现竖线，不要照抄字段说明。",
                kind="review", agent="daily_review",
                timeout=180, max_tokens=_TB.JUDGE_TOKENS, **pin)
        if isinstance(d, dict) and d.get("system_impact") in OK:
            # 记下"谁判的"：报告里要能看见，否则"今天变差了"这句话没有出处。
            d.setdefault("auditor_model", pick["model"])
            d["auditor_family"] = CK.model_family(d.get("auditor_model") or "")
            d["auditor_rank"] = pick["score"]
            if pick["degraded"]:
                d["auditor_degraded"] = pick["why"]
            return d
        print(f"  ! 判定模型两次都没给出合法 system_impact：{str(d)[:120]}",
              file=sys.stderr)
        return {}
    except Exception as exc:  # noqa: BLE001
        print(f"  ! 判定模型不可用：{type(exc).__name__}: {exc}", file=sys.stderr)
        return {}


# ── 报告 ────────────────────────────────────────────────────
def _render_verdict_head(v: dict) -> list[str]:
    if not v:
        return ["## 一句话", "", "（判定模型不可用，本报告只有确定性证据）", ""]
    lines = ["## 一句话", "", f"**{v.get('system_impact')}** — {v.get('summary', '')}", ""]
    # 判定者是谁必须写出来：这是唯一会下"系统变差了"这种结论的地方，
    # 报告里没有出处的话，人只能选择信或不信。
    _am = v.get("auditor_model") or ""
    if _am:
        _tail = f"家族 {v.get('auditor_family') or '?'}"
        if v.get("auditor_rank"):
            _tail += f"，rank {float(v['auditor_rank']):.0f}"
        if v.get("auditor_degraded"):
            _tail += f"，**降级**：{str(v['auditor_degraded'])[:60]}"
        lines += [f"判定者：`{_am}`（{_tail}）", ""]
    return lines


def _render_health_section(h: dict) -> list[str]:
    c = h["canary"]
    return [
        "## 系统现状（测出来的）", "",
        f"- canary：{c['passed']}/{c['total']}"
        + ("　**退化**" if c.get("regressed") else "　无退化")
        + (f"（失败：{'; '.join(c.get('fails_detail') or c['fails'])}）"
           if c.get("fails") else "")
        + (f"　抖动重跑通过：{', '.join(c['flaky'])}" if c.get("flaky") else ""),
        f"- test-core：{h.get('test_core')}",
        "- 失败单元：" + (
            "未知（服务后端/总线不可用）" if h.get("failed_units_unknown")
            else (", ".join(h["failed_units"]) if h.get("failed_units") else "无")),
        f"- 内存可用 {h.get('mem_available_mb')}MB｜负载 {h.get('load') or '未知'}"
        f"｜温度 {h.get('temp_c')}℃｜磁盘 {h.get('disk_used_pct')}%", ""]


def _render_commits_section(cs: list[dict], v: dict) -> list[str]:
    if not cs:
        return ["## 今天改了什么", "", "（窗口内没有提交）", ""]
    vd = {str(x.get("target")): x for x in (v.get("verdicts") or [])}
    lines = ["## 今天改了什么", "",
             "| 时间 | 提交 | 作者 | 改了什么 | 文件 | 影响 | 建议 |",
             "|---|---|---|---|---|---|---|"]
    for x in cs[:30]:
        j = vd.get(x["sha"], {})
        flag = ("**越权改冻结区**" if x["frozen_by_auto"]
                else ("（人工动冻结区）" if x["frozen"] else ""))
        lines.append(f"| {x['at']} | `{x['sha']}` | {x['author']} | "
                     f"{x['subject'][:46]} {flag} | {x['nfiles']} | "
                     f"{j.get('impact', '-')} | {j.get('action', '-')} |")
    lines.append("")
    return lines


def _render_attempts_section(ev: dict) -> list[str]:
    att = ev["life"]["attempts"]
    if not att:
        return []
    from collections import Counter
    cnt = Counter(a.get("verdict") for a in att)
    lines = ["## 自主线的尝试", "", f"- {len(att)} 次：{dict(cnt)}"]
    for x in ev["life"]["integrated"][:6]:
        lines.append(f"- 落地 `{x.get('commit')}` {', '.join(x.get('files') or [])[:60]}")
    lines.append("")
    return lines


def render(ev: dict, v: dict) -> str:
    h = ev["health"]
    cs = ev["commits"]
    L = [f"# 每日审核 · {ev['at'][:10]}", ""]
    L.append(f"窗口：{ev['since']} 起 {ev['window_hours']} 小时｜"
             f"提交 {len(cs)} 个｜自主线落地 {len(ev['life']['integrated'])} 件｜"
             f"尝试 {len(ev['life']['attempts'])} 次")
    L.append("")
    L += _render_verdict_head(v)
    L += _render_health_section(h)
    L += _render_commits_section(cs, v)
    L += _render_attempts_section(ev)

    if v.get("risks"):
        L += ["## 需要你看的", ""] + [f"- {r}" for r in v["risks"][:5]] + [""]
    if v.get("tomorrow"):
        L += ["## 明天优先", ""] + [f"- {r}" for r in v["tomorrow"][:3]] + [""]

    rev = [x for x in (v.get("verdicts") or []) if x.get("action") == "revert"]
    if rev:
        L += ["## 回滚方法（**没有自动执行**）", "",
              "回滚代价不对称：漏回滚是多跑一天，误回滚会连正确改动一起丢。", "",
              "```bash"]
        for x in rev:
            t = str(x.get("target") or "")
            if re.fullmatch(r"[0-9a-f]{6,40}", t):
                L.append(f"git -C ~/agent-stack revert --no-edit {t}   # {x.get('why', '')[:60]}")
        L += ["```", ""]
    L += ["---", "", f"生成：`python3 scripts/daily_review.py run`　"
                     f"报告目录：`{REPORTS}`"]
    return "\n".join(L) + "\n"


# 模型编出来的、本仓库不存在的东西。写进 backlog 只会让执行者白跑一轮。
_BAD_HINTS = ("pytest", "--run-frozen", "解冻", "unfreeze", "npm test")


def _actionable(item: str) -> bool:
    """这条建议能不能真的派活。

    两道闸：① 不能出现本仓库没有的工具/参数；② 提到的文件必须真实存在
    （允许省略 docs/ 前缀）。实测模型会写 `pytest --run-frozen` 和
    "在 ARCHITECTURE.md 中补全"（真实路径是 docs/ARCHITECTURE_ZH.md）——这类条目推下去
    只会让执行者去找一个不存在的文件。
    """
    low = item.lower()
    if any(b.lower() in low for b in _BAD_HINTS):
        return False
    paths = re.findall(r"[A-Za-z0-9_./-]+\.(?:py|md|json|yaml|sh)", item)
    if not paths:
        return False
    return all((STACK / p).exists() or (STACK / "docs" / p).exists() for p in paths)


def feed_backlog(v: dict, ev: dict) -> int:
    """把审核结论里的「明天优先」写进 backlog，让推进器明天真的去做。

    只收**可执行**的条目：必须提到一个具体文件（带 / 或 .py/.md）或一条命令。
    「盯一下 arch 的产物」这种没法派活，直接丢掉——写进 backlog 只会变成
    一条永远推不动的垃圾。
    """
    items = [str(x).strip() for x in (v.get("tomorrow") or []) if str(x).strip()]
    if not items:
        return 0
    backlog = LIFE / "backlog.jsonl"
    backlog.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now()
    n = 0
    with backlog.open("a", encoding="utf-8") as f:
        for it in items[:3]:
            if not _actionable(it):
                continue
            rec = {"rule": "daily-review",
                   "problem": it[:200],
                   "evidence": f"每日审核 {ev['at'][:10]} 的判定："
                               f"{str(v.get('summary') or '')[:80]}",
                   "metric": "改完之后 python3 tests/test-core.py 仍全绿",
                   "cost": "约 5k token / 10 分钟",
                   "id": f"review-{now.strftime('%Y%m%d')}-{n}",
                   "at": now.strftime("%Y-%m-%d %H:%M:%S"),
                   "reuse": None, "ts": now.timestamp(),
                   "source": "daily-review"}
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            n += 1
    return n


def deliver(path: Path, ev: dict, v: dict) -> None:
    """写索引 + 给 human 发一条消息。"""
    REPORTS.mkdir(parents=True, exist_ok=True)
    idx = REPORTS / "index.md"
    line = (f"- {ev['at'][:10]} · {v.get('system_impact', '?')} · "
            f"{len(ev['commits'])} 提交 · "
            f"{sum(1 for x in (v.get('verdicts') or []) if x.get('action') == 'revert')} 条回滚建议"
            f" · [{path.name}]({path.name})")
    if idx.is_file():
        text = idx.read_text(encoding="utf-8")
        if not text.strip():
            text = "# 每日审核索引\n\n"
    else:
        text = "# 每日审核索引\n\n"
    # 同一天重跑就**替换**那一行，不追加。否则跑两次索引里会出现
    # "· ? ·"（判定失败那次）和 "· better ·" 两条同日期记录。
    day = ev["at"][:10]
    kept = [l for l in text.splitlines() if not l.startswith(f"- {day} ·")]
    idx.write_text("\n".join(kept).rstrip() + "\n" + line + "\n", encoding="utf-8")
    STATE.write_text(json.dumps({"date": ev["at"][:10],
                                 "impact": v.get("system_impact"),
                                 "commits": len(ev["commits"]),
                                 "canary": ev["health"]["canary"].get("passed"),
                                 "test_core": ev["health"].get("test_core"),
                                 "at": ev["at"]}, ensure_ascii=False, indent=1),
                     encoding="utf-8")
    # **闭环的关键一步**：把「明天优先」写进 backlog，推进器明天会真的去做。
    # 不写的话，审核就只是一份报告——看了、点了头、然后什么都不变。
    fed = feed_backlog(v, ev)
    if fed:
        print(f"  已把 {fed} 条「明天优先」写进 backlog（推进器会挑）")

    # 给 human 发一条摘要（走既有的文件队列，看板/收件箱能看到）
    try:
        sys.path.insert(0, str(_hermes_dir() / "autonomous"))
        try:
            from agent_communication import Message, send_message
        except Exception:  # noqa: BLE001  # noqa: swallow（没装 Hermes → 仓库自己的本地队列兼容层，同一份磁盘契约）
            from agent_stack.gateways.message.hermes_compat import (
                Message,
                send_message,
            )
        body = (f"每日审核 {ev['at'][:10]}：{v.get('system_impact', '?')}｜"
                f"提交 {len(ev['commits'])}｜canary {ev['health']['canary'].get('passed')}/8｜"
                f"{v.get('summary', '')[:120]}\n报告：{path}")
        send_message("human", Message(sender="daily-review", recipient="human",
                                      type="response", content=body))
    except Exception as exc:  # noqa: BLE001
        print(f"  ! 消息未投递（报告已落盘）：{type(exc).__name__}: {exc}",
              file=sys.stderr)


# ── 入口 ────────────────────────────────────────────────────
def cmd_run(args) -> int:
    ev = collect(args.hours)
    v = {} if args.no_model else judge(ev)
    text = render(ev, v)
    if args.dry_run:
        print(text)
        return 0
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"{ev['at'][:10]}.md"
    # **上游抖动不许覆盖掉一份有结论的报告**。实测 18:40 那次网关 503，
    # 判定拿不到，于是把上午那份 "better" 的报告冲成了"无判定"。
    if not v and path.is_file():
        try:
            old = path.read_text(encoding="utf-8")
        except OSError:
            old = ""
        if re.search(r"\*\*(better|neutral|worse)\*\*", old):
            print("  ! 本次判定不可用（上游），保留已有报告不覆盖")
            return 0
    path.write_text(text, encoding="utf-8")
    deliver(path, ev, v)
    print(f"报告已写：{path}")
    print(f"判定：{v.get('system_impact', '（无）')}｜"
          f"提交 {len(ev['commits'])}｜canary {ev['health']['canary'].get('passed')}/8")
    if args.auto_revert:
        bad = [x for x in (v.get("verdicts") or [])
               if x.get("action") == "revert" and re.fullmatch(r"[0-9a-f]{6,40}",
                                                               str(x.get("target") or ""))]
        if v.get("system_impact") == "worse" and bad:
            for x in bad:
                # revert 落新提交，身份显式给（硬化关全局配置）
                print(f"  自动回滚 {x['target']}：{_git_sh('-c', 'user.name=daily-review', '-c', 'user.email=daily-review@local', 'revert', '--no-edit', x['target'])}")
    return 0


def cmd_show(args) -> int:
    d = args.date or datetime.now().strftime("%Y-%m-%d")
    p = REPORTS / f"{d}.md"
    if not p.is_file():
        print(f"没有 {d} 的报告（{p}）", file=sys.stderr)
        return 1
    print(p.read_text(encoding="utf-8"))
    return 0


def cmd_status(_args) -> int:
    if not REPORTS.is_dir():
        print("还没有任何报告。先跑：python3 scripts/daily_review.py run")
        return 1
    idx = REPORTS / "index.md"
    print(idx.read_text(encoding="utf-8") if idx.is_file() else "（索引为空）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="每日审核：改了什么、系统受不受影响")
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("run", help="生成今天的报告")
    r.add_argument("--hours", type=int, default=24)
    r.add_argument("--dry-run", action="store_true", help="只打印，不写文件")
    r.add_argument("--no-model", action="store_true", help="只用确定性证据，不调模型")
    r.add_argument("--auto-revert", action="store_true",
                   help="worse + 有 harmful 提交时才真回滚（默认只给命令）")
    r.set_defaults(func=cmd_run)
    s = sub.add_parser("show", help="看某天的报告")
    s.add_argument("date", nargs="?")
    s.set_defaults(func=cmd_show)
    t = sub.add_parser("status", help="看索引")
    t.set_defaults(func=cmd_status)
    a = ap.parse_args()
    if not getattr(a, "func", None):
        ap.print_help()
        return 1
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())
