#!/usr/bin/env python3
"""metrics.py — 用数据判断"这套东西到底有没有在变好"

为什么单独一个脚本
------------------
需求里列了十个指标（有效问题发现率、提案可执行率、实施成功率、测试通过率、
集成成功率、回滚率、平均修复时间、每次改进的模型调用量……）。
这些数如果每次靠手算，就永远不会有结论。

数据来源
--------
- `~/life/archive/*.jsonl`   每轮的结论（问题/审计/是否落地/缺陷）
- `~/life/state.json`        轮次、尝试、落地记录
- `~/.hermes/cron/usage_audit.jsonl`  周期性任务的 token 消耗
- `~/.hermes/skills/.usage.json`      skill 使用情况
- 容器与网关请求表            组件是否有实际流量

用法
----
    metrics.py            打印报告
    metrics.py --json     输出 JSON（给 life loop 当发现源用）
    metrics.py --days 7   只看最近 N 天
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from agent_stack.ports import exec as PEXEC  # 唯一执行实现

import priv as PRIV  # noqa: E402  特权动作唯一通路（docker 组已摘）

from agent_stack.runtime.paths import home as _paths_home

HOME = _paths_home()
LIFE = HOME / "life"
ARCHIVE = LIFE / "archive"
STATE = LIFE / "state.json"
CRON_USAGE = HOME / ".hermes" / "cron" / "usage_audit.jsonl"
SKILL_USAGE = HOME / ".hermes" / "skills" / ".usage.json"
FLM_DB = HOME / "free-llm-stack" / "flm-data" / "freeapi.db"


def _load_json(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return default


def archive_records(days: int = 0) -> list[dict]:
    out = []
    if not ARCHIVE.is_dir():
        return out
    cutoff = datetime.now() - timedelta(days=days) if days else None
    for f in sorted(ARCHIVE.glob("*.jsonl")):
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                r = json.loads(line)
            except Exception:  # noqa: BLE001  # noqa: swallow（归档里的坏行跳过，其余记录照样进指标）
                continue
            if cutoff:
                try:
                    if datetime.strptime(r.get("ts", ""), "%Y-%m-%d %H:%M:%S") < cutoff:
                        continue
                except Exception:  # noqa: BLE001  # noqa: swallow（时间戳格式不认识就保留这条：宁多一条也不误删真记录）
                    pass
            out.append(r)
    return out


def _rate(numer: float, denom: float) -> float:
    """比率保留三位；分母为 0 时记 0（不写假的无穷/NaN）。"""
    return round(numer / denom, 3) if denom else 0


def _classify_loop_records(recs: list[dict]) -> dict:
    """把每轮记录按 verdict/kind 与失败阶段归类成计数。

    关键区分：error 可能来自 propose（模型没吐出方案）也可能来自 implement
    （会话失败/没产出文件）。老记录没有 stage 字段，按"实现失败"处理
    （历史上 error 全是实现阶段）。
    """
    verdicts: Counter = Counter()
    kinds: Counter = Counter()
    integrated = rejected = errored = manual = 0
    err_impl = err_prop = 0
    last_error_stage = None
    for r in recs:
        verdicts[r.get("verdict")] += 1
        kinds[r.get("kind")] += 1
        if r.get("integrated"):
            integrated += 1
        verdict = r.get("verdict")
        if verdict == "reject":
            rejected += 1
        elif verdict == "error":
            errored += 1
            stage = r.get("stage") or "implement"
            last_error_stage = stage
            if stage == "propose":
                err_prop += 1
            else:
                err_impl += 1
        elif verdict == "manual":
            manual += 1
    return {
        "verdicts": verdicts, "kinds": kinds,
        "integrated": integrated, "rejected": rejected, "errored": errored,
        "manual": manual, "err_impl": err_impl, "err_prop": err_prop,
        "last_error_stage": last_error_stage,
    }


def loop_metrics(recs: list[dict]) -> dict:
    n = len(recs)
    if not n:
        return {"rounds": 0}
    c = _classify_loop_records(recs)
    # "可执行"= 不是 error（模型没吐出可用方案）也不是 manual（本来就该人做）
    actionable = n - c["errored"] - c["manual"]
    return {
        "rounds": n,
        "verdicts": dict(c["verdicts"]),
        "kinds": dict(c["kinds"]),
        "proposal_actionable_rate": _rate(actionable, n),
        "audit_reject_rate": _rate(c["rejected"], actionable),
        "integration_rate": _rate(c["integrated"], n),
        "model_error_rate": _rate(c["errored"], n),
        "implement_error_rate": _rate(c["err_impl"], n),
        "propose_error_rate": _rate(c["err_prop"], n),
        "last_error_stage": c["last_error_stage"],
        "manual_rate": _rate(c["manual"], n),
    }


def token_metrics(days: int = 1) -> dict:
    """周期性任务的 token 消耗——这是最容易失控的一项。"""
    if not CRON_USAGE.exists():
        return {}
    cutoff = datetime.now() - timedelta(days=days)
    total = 0
    today_total = 0
    today_str = datetime.now().date().isoformat()
    by_job: Counter = Counter()
    for line in CRON_USAGE.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            r = json.loads(line)
        except Exception:  # noqa: BLE001  # noqa: swallow（用量流水的坏行跳过，其余照样按天聚合）
            continue
        ts = (r.get("ts") or "").replace("Z", "")
        try:
            when = datetime.fromisoformat(ts)
        except Exception:  # noqa: BLE001  # noqa: swallow（时间戳解析不了就跳过这条，不给它记进任何一天）
            continue
        if when < cutoff:
            continue
        t = int(r.get("total_tokens") or 0)
        total += t
        if ts.startswith(today_str):
            today_total += t
        by_job[(r.get("job_id") or "?")[:12]] += t
    return {"cron_tokens_window": total,
            "cron_tokens_today": today_total,
            "window_days": days,
            "cron_tokens_per_day": int(total / max(days, 1)),
            "top_jobs": by_job.most_common(5)}


def skill_metrics() -> dict:
    d = _load_json(SKILL_USAGE, {})
    if not isinstance(d, dict):
        return {}
    # 字段名是 use_count / view_count（不是 use / view）
    skills = d.get("skills") or d
    used, never = [], []
    for name, v in (skills.items() if isinstance(skills, dict) else []):
        if not isinstance(v, dict):
            continue
        n = int(v.get("use_count", 0) or 0) + int(v.get("view_count", 0) or 0)
        (used if n > 0 else never).append((name, n))
    used.sort(key=lambda x: -x[1])
    return {"skills_used": len(used), "skills_never_used": len(never),
            "top_skills": used[:5], "dead_skills": [n for n, _ in never][:10]}


def component_metrics() -> dict:
    """容器有没有实际流量——用网关请求表对比。"""
    out: dict = {"containers": [], "upstreams": []}
    try:
        import subprocess
        # 走 priv-exec：docker 组已摘，直连 socket 会失败。
        r = PEXEC.run(PRIV.docker(["docker", "stats"]),
                           capture_output=True, text=True, timeout=25)
        for line in (r.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                out["containers"].append({"name": parts[0], "mem": parts[1]})
    except Exception as exc:  # noqa: BLE001
        # 不能静默：docker 组摘掉后只剩 priv-exec 一条通路，它一失败
        # 容器指标就永久为空，而报表看起来只是"没有容器在跑"。
        out["containers_error"] = f"{type(exc).__name__}: {exc}" 
    if FLM_DB.exists():
        try:
            c = sqlite3.connect(f"file:{FLM_DB}?mode=ro", uri=True, timeout=3)
            for row in c.execute(
                "select coalesce(nullif(k.label,''),k.platform) lbl, count(r.id) n "
                "from api_keys k left join requests r on r.key_id=k.id "
                "group by k.id order by n desc"):
                out["upstreams"].append({"label": row[0], "calls": row[1]})
            c.close()
        except Exception:  # noqa: BLE001  # noqa: swallow（网关库查不动（被锁/表没建）就不列 upstreams，其余指标照样返回）
            pass
    return out


def org_metrics() -> dict:
    """组织级：哪些 agent / 组件长期没有贡献。"""
    leases = HOME / ".hermes" / "state" / "model-leases"
    seen_agents = set()
    if leases.is_dir():
        for f in leases.glob("*.json"):
            seen_agents.add(f.stem)
    # 从 bridge 日志里捞出现过的 agent
    log = HOME / ".hermes" / "autonomous" / "logs" / "agent-bridge.log"
    if log.exists():
        import re
        for line in log.read_text(encoding="utf-8", errors="replace").splitlines()[-500:]:
            for m in re.findall(r"→\s*(\w+)\s*→\s*(\w+)", line):
                seen_agents.update(m)
    return {"agents_seen": sorted(a for a in seen_agents if a)}


def render(m: dict) -> str:
    lines = ["自主循环指标", "─" * 52]
    lm = m.get("loop", {})
    if not lm.get("rounds"):
        lines.append("  还没有任何一轮记录（先跑 life.py run）")
    else:
        lines.append(f"  轮次            {lm['rounds']}")
        lines.append(f"  提案可执行率    {lm['proposal_actionable_rate']:.0%}"
                     f"   （排除模型没出方案的轮次）")
        lines.append(f"  审计驳回率      {lm['audit_reject_rate']:.0%}")
        lines.append(f"  集成成功率      {lm['integration_rate']:.0%}")
        # 归因必须分开：两者修法完全不同。
        # 实测教训：把实现失败显示成"模型失败率"，就会去修提议器（它本来没事），
        # 一天 12 次额度里 8 次浪费在这条假诊断上。
        lines.append(f"  实现失败率      {lm.get('implement_error_rate', 0):.0%}"
                     f"   （会话失败/没产出文件）")
        lines.append(f"  提议失败率      {lm.get('propose_error_rate', 0):.0%}"
                     f"   （模型没吐出可用 JSON）")
        lines.append(f"  交人处理率      {lm['manual_rate']:.0%}")
        lines.append(f"  结论分布        {lm['verdicts']}")
    tm = m.get("tokens", {})
    if tm:
        lines.append("")
        today = tm.get("cron_tokens_today")
        lines.append(f"  cron token/天   {tm['cron_tokens_per_day']:,}"
                     f"  （近 {tm['window_days']} 天窗口）")
        if today is not None:
            lines.append(f"  cron 今天用量   {today:,}"
                         f"   （0 = 没有周期任务在烧 token）")
        for j, t in tm.get("top_jobs") or []:
            lines.append(f"      {j}  {t:,}")
    sm = m.get("skills", {})
    if sm:
        lines.append("")
        lines.append(f"  skill 使用      用过 {sm['skills_used']} / 从未用过 {sm['skills_never_used']}")
        if sm.get("dead_skills"):
            lines.append(f"      从未用过的（前 5）：{', '.join(sm['dead_skills'][:5])}")
    om = m.get("org", {})
    if om.get("agents_seen"):
        lines.append("")
        lines.append(f"  出现过的 agent  {', '.join(om['agents_seen'][:10])}")
    cm = m.get("components", {})
    if cm.get("upstreams"):
        lines.append("")
        lines.append("  上游调用量：" + "  ".join(
            f"{u['label']}={u['calls']}" for u in cm["upstreams"][:8]))
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="自主循环与资源指标")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--days", type=int, default=0, help="只看最近 N 天（0=全部）")
    args = ap.parse_args()

    recs = archive_records(args.days)
    m = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "loop": loop_metrics(recs),
        "tokens": token_metrics(max(args.days, 1)),
        "skills": skill_metrics(),
        "org": org_metrics(),
        "components": component_metrics(),
    }
    if args.json:
        print(json.dumps(m, ensure_ascii=False, indent=2))
    else:
        print(render(m))
    return 0


if __name__ == "__main__":
    sys.exit(main())
