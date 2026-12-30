"""observe、客观事实采集与发现派生（自 scripts/life.py 拆出；全局通过 life 宿主代理读取）。"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, date
from pathlib import Path

from agent_stack.apps.life_runtime import host as _H


def _docker_stats() -> list[dict]:
    out = _H().sh(_H().PRIV.docker(["docker", "stats"]), timeout=25)
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        m = re.match(r"([\d.]+)([KMG]i?B)", parts[1])
        mb = 0.0
        if m:
            v = float(m.group(1))
            mb = {"B": v / 1e6, "KB": v / 1e3, "KIB": v / 1e3,
                  "MB": v, "MIB": v, "GB": v * 1000, "GIB": v * 1000}.get(
                      m.group(2).upper(), v)
        rows.append({"name": parts[0], "mem_mb": round(mb), "cpu": parts[2]})
    return rows


def _upstream_usage(hours: int = 24) -> list[dict]:
    """各上游近 N 小时的调用量——判断"占着内存但不干活"。"""
    db = _H().HOME / "free-llm-stack" / "flm-data" / "freeapi.db"
    if not db.exists():
        return []
    import sqlite3
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3)
        rows = c.execute(
            "select k.platform, coalesce(nullif(k.label,''),'-') lbl, count(r.id) n, "
            "sum(case when r.status='success' then 1 else 0 end) ok "
            "from api_keys k left join requests r on r.key_id=k.id "
            f"and r.created_at >= datetime('now', '-{hours} hours') "
            "group by k.id order by n desc"
        ).fetchall()
        c.close()
        return [{"platform": r[0], "label": r[1], "calls": r[2], "ok": r[3] or 0} for r in rows]
    except Exception:  # noqa: BLE001  # noqa: swallow（api_keys用量查询失败返回空表，观测页该区块留空）
        return []


def _read_memory() -> dict:
    """内存遥测；读不出留空 dict，下游 .get() 显示未知而非编数。"""
    mem: dict = {}
    try:
        from agent_stack.runtime.platform_resources import memory_status
        reading = memory_status()
        if reading.known:
            if reading.total_mb is not None:
                mem["MemTotal"] = int(reading.total_mb)
            mem["MemAvailable"] = int(reading)
    except Exception:  # noqa: BLE001  # noqa: swallow（内存遥测读不出就留空 dict，下游 .get() 显示未知而不是编一个数）
        pass
    return mem


def _read_temperature():
    """读热区温度；平台不支持/读不出返回 None。"""
    try:
        return round(int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000, 1)
    except Exception:  # noqa: BLE001  # noqa: swallow（热区温度读不出返回None，平台不支持时不编造温度）
        return None


def _service_states(units: list[str]) -> dict[str, str]:
    """逐个查服务状态；查不到显式 unknown（不默认 inactive）。

    走统一服务层 services.status（S3b），Linux 后端等价旧
    `systemctl --user is-active`；服务层缺失/异常时全部 unknown。
    """
    try:
        from agent_stack.ops import services
        from agent_stack.ops.loopd import service_state_text
    except Exception:  # noqa: BLE001  # noqa: swallow（S3a 未就绪：unknown）
        return {u: "unknown" for u in units}
    out: dict[str, str] = {}
    for u in units:
        try:
            out[u] = service_state_text(services.status(u))
        except Exception:  # noqa: BLE001  # noqa: swallow（单个单元失败不拖垮采集）
            out[u] = "unknown"
    return out


def _failed_user_units() -> list[str] | None:
    """用户总线失败单元；总线不可达/服务层不支持时返回 None（未知）。"""
    try:
        from agent_stack.ops import services
        if not services.has_bus():
            return None
        return list(services.failed_units() or [])
    except Exception:  # noqa: BLE001  # noqa: swallow（问不到≠没有失败单元）
        return None


def _task_status_counts(tdir: Path) -> dict:
    """按 queued/running/completed/failed 统计任务 JSON 数，目录不存在则跳过。"""
    return {s: len(list((tdir / s).glob("*.json")))
            for s in ("queued", "running", "completed", "failed")
            if (tdir / s).is_dir()}


def _count_log_errors() -> int:
    """近 24h 自治日志中的 ERROR/Traceback 行数（只数不读内容）；坏文件跳过。"""
    err = 0
    for lg in (_H().HOME / ".hermes" / "autonomous" / "logs").glob("*.log"):
        try:
            with lg.open(encoding="utf-8", errors="replace") as f:
                for line in f:
                    if "ERROR" in line or "Traceback" in line:
                        err += 1
        except Exception:  # noqa: BLE001  # noqa: swallow（单个日志文件读不动就跳过它，错误计数少算这一个）
            pass
    return err


def observe() -> dict:
    facts: dict = {"ts": _H().now()}

    facts["mem"] = _read_memory()

    du = shutil.disk_usage("/")
    facts["disk"] = {"total_gb": round(du.total / 1e9), "used_pct": round(du.used / du.total * 100, 1)}
    facts["temp_c"] = _read_temperature()
    la = _H().PPROC.loadavg()
    facts["load"] = [round(x, 2) for x in la] if la else None

    units = ["hermes-gateway", "hermes-dashboard",
             "agent-bridge.path", "agent-dashboard", "bot-desktop", "bot-novnc"]
    facts["services"] = _service_states(units)
    # 用户总线失败单元；问不到时 None（区别于"确认没有失败单元"的 []）。
    facts["failed_user"] = _failed_user_units()
    # 系统总线（如 xrdp）需要 S3a 给 services 增加 system scope；
    # 在那之前不伪造系统级 failed 列表，显式 None（未知）。
    facts["failed_system"] = None

    facts["containers"] = _H()._docker_stats()
    facts["upstreams"] = _H()._upstream_usage()

    tdir = _H().HOME / ".hermes" / "autonomous" / "tasks"
    facts["tasks"] = _task_status_counts(tdir)

    # 近 24h 的错误行数（只数不读内容，够判断趋势）
    facts["log_errors"] = _count_log_errors()
    return facts


def _finding_mem_waste(facts: dict) -> list[dict]:
    """大内存低使用：容器占内存但近 24h 几乎没被调用。"""
    out: list[dict] = []
    mem = facts.get("mem") or {}
    total = mem.get("MemTotal") or 1
    avail = mem.get("MemAvailable") or 0
    usage = {u["label"]: u for u in facts.get("upstreams") or []}
    for c in facts.get("containers") or []:
        if c["mem_mb"] < 250:
            continue
        key = {"omniroute": "omniroute-ddgw", "freellmapi": "g4f-keyless"}.get(c["name"], "")
        calls = usage.get(key, {}).get("calls", None) if key else None
        if calls is not None and calls < 20:
            out.append({
                "id": f"mem-{c['name']}",
                # 2026-11-01 更正：原注释写「白名单只允许重启容器」，是错的。
                # `priv-exec docker-update-memory <容器> <字节>` 自 10-30 起就存在、
                # 免密、有界（128MiB..2GiB，容器限定 freellmapi/g4f/magpie/
                # omniroute/omniroute-shim）、记 /var/log/priv-exec.log。
                # 实测：`sudo -n /usr/local/bin/priv-exec docker-update-memory
                # nosuchcontainer 134217728` → 拒绝（rc=3，通道通、只是拒绝非法参数）。
                #
                # 那为什么仍然判 manual：**实现者在 bwrap 沙箱里跑不了 sudo**
                # （no_new_privs 会挡住，rc=1），而现在没有「特权执行器」这一层。
                # 所以卡点不是权限，是缺一条非沙箱、只允许调 priv-exec 的执行通道。
                # （特权通道缺口的实测记录即上文；旧专题笔记已删，不再引用。）
                "needs": "docker-resize",
                "severity": "medium",
                "title": f"{c['name']} 占 {c['mem_mb']}MB，近 24h 仅 {calls} 次调用",
                "evidence": f"docker stats mem={c['mem_mb']}MB；FreeLLMAPI 记录该上游 24h 调用 {calls} 次"
                            f"（成功 {usage.get(key, {}).get('ok', 0)}）；整机可用内存 {avail}MB/{total}MB",
                "measurable": "停止或降配后，整机可用内存应上升 ≥200MB，且主链路成功率不变",
            })
    return out


def _finding_failed_units(facts: dict) -> dict | None:
    """失败单元：排除结构性必然失败的环境属性单元。"""
    bad = [u for u in (facts.get("failed_user") or []) + (facts.get("failed_system") or [])
           if u and not u.startswith("●") and u.strip() not in _H()._IGNORE_UNITS]
    if not bad:
        return None
    return {
        "id": "failed-units",
        "needs": "sudo",
        "severity": "low",
        "title": f"{len(bad)} 个单元处于 failed 状态",
        "evidence": ", ".join(bad[:6]),
        "measurable": "处理后失败单元列表为空或只剩已知无害项（Linux 可用 "
                      "`systemctl --user list-units --state=failed` 复核）",
    }


def _finding_services_down(facts: dict) -> dict | None:
    """服务掉线。unknown（总线/后端问不到）与 not-installed（本机未安装）
    都不算掉线：前者是采集故障，后者本来就没有东西在跑/可重启。"""
    services = facts.get("services") or {}
    excluded = ("active", "unknown", "not-installed")
    down = [k for k, v in services.items() if v not in excluded]
    if not down:
        return None
    return {
        "id": "services-down",
        "severity": "high",
        "title": f"{len(down)} 个服务不在 active",
        "evidence": ", ".join(f"{k}={v}" for k, v in services.items()
                              if v not in excluded),
        "measurable": "全部恢复 active，且 dashboard /api/state 能正常返回",
    }


def _finding_swap_pressure(facts: dict) -> dict | None:
    """swap 压力：判据从"用了多少 swap"改成"是不是真的在换页"。

    原来只要 swap 用量 > 25% 就报 medium + needs sudo。这台 4GB 机器跑
    多个 agent 会话，swap 常年 40%——那是内核把冷页停在那儿，不是故障。
    结果每轮都报一条"swap 已用 1228MB"，而修它需要 root，只能标 manual。
    一条永远为真、又永远做不了的报告，等于噪音。

    真压力的特征是：swap 用得多 **且** 可用内存已经很低（马上要开始换页）。
    只看 swap 用量会把"安静停着的冷页"误判成"内存不够"。
    """
    mem = facts.get("mem") or {}
    total = mem.get("MemTotal") or 1
    avail = mem.get("MemAvailable") or 0
    swap_total = mem.get("SwapTotal") or 0
    swap_used = swap_total - (mem.get("SwapFree") or 0)
    _mem_low = avail * 5 < total          # MemAvailable < 20%
    if not (swap_total and _mem_low and swap_used / swap_total > 0.5):
        return None
    return {
        "id": "swap-pressure",
        # swapoff/swapon 需要 root，不在白名单里
        "needs": "sudo",
        "severity": "medium",
        "title": f"swap 已用 {swap_used}MB / {swap_total}MB",
        "evidence": f"可用内存 {avail}MB；负载 {facts.get('load') or '未知'}",
        "measurable": "释放常驻进程后 swap 使用下降，或可用内存上升 ≥150MB",
    }


def _finding_task_failures(facts: dict) -> dict | None:
    """任务失败堆积。"""
    t = facts.get("tasks") or {}
    if (t.get("failed") or 0) <= 0:
        return None
    return {
        "id": "task-failures",
        "severity": "medium",
        "title": f"{t['failed']} 个任务处于 failed",
        "evidence": f"queued={t.get('queued')} completed={t.get('completed')}",
        "measurable": "失败任务归零或全部归档，且失败原因有记录",
    }


def _metrics_module(spec_name: str):
    """按路径加载同目录的 metrics.py（life 与 scripts 同层，不依赖包导入）。"""
    import importlib.util as _iu
    spec = _iu.spec_from_file_location(spec_name, _H().STACK / "scripts" / "metrics.py")
    mx = _iu.module_from_spec(spec)
    spec.loader.exec_module(mx)
    return mx


def _finding_dead_skills() -> dict | None:
    """组织级：从未被用过的 skill（占了上下文，却从没帮上忙）。"""
    try:
        sm = _H()._metrics_module("mx").skill_metrics()
        dead = sm.get("dead_skills") or []
        if len(dead) < 3:
            return None
        return {
            "id": "dead-skills",
            "severity": "low",
            "title": f"{len(dead)} 个 skill 从未被使用",
            "evidence": f"用过 {sm.get('skills_used')} 个，从未用过 {len(dead)} 个："
                        + ", ".join(dead[:6]),
            "measurable": "处理后可让 skills 索引里不再有长期零使用的条目，"
                          "且 `hermes skills list --enabled-only` 仍能正常加载",
        }
    except Exception:  # noqa: BLE001  # noqa: swallow（这条"skill 从未使用"的证据算不出就少一条建议，不该拖垮整轮提案）
        return None


def _finding_unreliable_impl() -> dict | None:
    """组织级：实现阶段失败率过高（归因必须诚实：不是提议模型的问题）。"""
    try:
        mx2 = _H()._metrics_module("mx2")
        # 只看最近 N 轮：历史失败（修复前的）不该一直压着指标
        win = int((_H().cfg().get("metrics_window_rounds") or 5))
        recs = mx2.archive_records(0)[-win:]
        lm = mx2.loop_metrics(recs)
        # 只有"最近一轮也失败"才报：否则修复完成后这个指标会一直压着，
        # 每轮都去修同一处，修不动又失败，形成自我强化。
        #
        # 归因必须诚实：之前把「实现阶段失败」写成「提议模型失败率」，
        # 于是每轮都去修提议器（它本来没问题），修完照样失败 →
        # 同一条假诊断重复出现，一天 12 次额度里 8 次浪费在这上面。
        last_failed = bool(recs) and recs[-1].get("verdict") == "error"
        rate = lm.get("implement_error_rate", 0) or 0
        if not (last_failed and lm.get("rounds", 0) >= 4 and rate > 0.3):
            return None
        sig = ""
        try:
            sig = _H().last_impl_error_signature() or ""
        except Exception:  # noqa: BLE001  # noqa: swallow（实现错误签名取不到记空串，告警条目本身仍发出）
            sig = ""
        return {
            "id": "implement-unreliable",
            "severity": "medium",
            "title": "实现阶段反复失败（不是提议模型的问题）",
            "evidence": f"最近 {lm['rounds']} 轮里 {int(rate * lm['rounds'])} 轮"
                        f"实现阶段没产出产物；最近一次的报错：{sig or '（无记录）'}",
            "measurable": "连续 3 轮实现阶段 rc=0 且有产物；"
                          "若报错含 'too long for auto:'，说明回退链里还有窗口过小的档位",
        }
    except Exception:  # noqa: BLE001  # noqa: swallow（实现阶段失败率那条建议：算不出就少这一条，其余提案照走）
        return None


def _manual_title_counts() -> dict[str, int]:
    """最近 10 条归档里被判 manual 的发现标题计数（去数字后归一）。"""
    counts: dict[str, int] = {}
    for f in sorted(_H().ARCHIVE.glob("*.jsonl"))[-10:]:
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                r = json.loads(line)
            except Exception:  # noqa: BLE001  # noqa: swallow（归档里的坏行跳过，其余记录照样进 manual 计数）
                continue
            if r.get("verdict") != "manual":
                continue
            # 用发现的原标题统计，不用提案改写后的 problem——
            # 否则"同一个问题判了 2 次 manual"永远数不到一起。
            k = re.sub(r"\d+(\.\d+)?", "#",
                       str(r.get("finding_title") or r.get("problem") or ""))[:20]
            counts[k] = counts.get(k, 0) + 1
    return counts


def _evidence_hash(text: str) -> str:
    """发现证据的短哈希：证据一变，静音就失效。"""
    return hashlib.sha1((text or "").strip().encode("utf-8")).hexdigest()[:12]


def _is_still_muted(mute_rec: dict, fid: str, ev: str,
                    ttl_h: float, now_ts: float) -> bool:
    """静音仍有效 = 证据哈希没变且未超过 TTL。"""
    rec = mute_rec.get(fid) or {}
    if not rec:
        return False
    age_h = (now_ts - float(rec.get("at") or 0)) / 3600
    return rec.get("ev") == ev and age_h < ttl_h


def _mark_muted(mute_rec: dict, fid: str, ev: str,
                now_ts: float, persist: bool) -> None:
    """记录静音 (证据哈希, 时间)；证据变了重新计时。persist=False 只读不写。"""
    if not fid or not persist:
        return
    rec = mute_rec.get(fid) or {}
    if rec.get("ev") != ev:      # 证据变了就重新计时
        mute_rec[fid] = {"ev": ev, "at": now_ts}


def _apply_mute_filter(out: list[dict], persist: bool) -> list[dict]:
    """静音与自动静音：反复被判 manual 的问题不要再试。

    **静音必须有期限，且证据一变就解除。**
    原来 muted_findings 里的 id 是**永久**跳过（`if f["id"] in muted: continue`），
    连证据都不看。后果：某个服务长期 failed，被静音后再也不会被提出来——
    自主循环看起来一切正常，而故障一直存在。这与"静音是为了不重复提同一个
    已判 manual 的问题"的本意不符：状态变了就不是同一个问题了。

    现在：静音记 (证据哈希, 静音时间)。证据变了 → 立即解除；
    超过 muted_ttl_hours → 也解除，重新评估一次。
    """
    try:
        c = _H().cfg()
        muted = set(c.get("muted_findings") or [])
        limit_manual = int(c.get("mute_after_manual", 2))
        ttl_h = float(c.get("muted_ttl_hours", 24))
        st_m = _H().load_state()
        mute_rec: dict = st_m.get("muted") or {}
        now_ts = time.time()


        manual_titles: dict[str, int] = {}
        if limit_manual > 0 and out:
            manual_titles = _H()._manual_title_counts()

        kept = []
        for f in out:
            fid = f.get("id") or ""
            ev = _H()._evidence_hash(f.get("evidence") or "")
            if fid in muted:
                if _H()._is_still_muted(mute_rec, fid, ev, ttl_h, now_ts):
                    continue
                # 证据变了或静音到期：**放出来评估一次**，然后按新证据重新计时。
                # 不这么做的话，被静音的 id 会每轮都放出来（配置里那条永远在）。
                was = fid in mute_rec
                _H()._mark_muted(mute_rec, fid, ev, now_ts, persist)
                if was:
                    print(f"[unmute] {fid}：证据已变化或静音到期，本轮重新评估")
                kept.append(f)
                continue
            k = re.sub(r"\d+(\.\d+)?", "#", f.get("title") or "")[:20]
            if limit_manual > 0 and manual_titles.get(k, 0) >= limit_manual:
                key = f"manual:{k}"
                if _H()._is_still_muted(mute_rec, key, ev, ttl_h, now_ts):
                    continue
                _H()._mark_muted(mute_rec, key, ev, now_ts, persist)
                continue      # 本轮先不提；证据变了或过了 TTL 会重新出现
            kept.append(f)
        out = kept

        st_m["muted"] = mute_rec
        if persist:
            _H().save_state(st_m)
    except Exception:  # noqa: BLE001  # noqa: swallow（降噪/静音整段跑挂就不降噪：宁可这轮多提几条，也别因状态读不出而不提）
        pass
    return out


def _finding_loop_stalled() -> dict | None:
    """循环停滞：很久没有真正落地过改动。

    这条只作为健康指标展示，不参与选任务——让循环去"修循环本身"是自我指涉，
    只会产出一堆关于循环的元讨论，不产生任何实际改动。
    """
    st = _H().load_state()
    if st.get("last_integrated_at"):
        return None
    return {
        "id": "loop-stalled",
        "severity": "high",
        "actionable": False,
        "title": "自主循环从未真正落地过任何改动",
        "evidence": f"累计 {st.get('cycles', 0)} 轮；integrated 记录为空",
        "measurable": "至少有一条改动通过审计并进入 git 历史",
    }


def derive_findings(facts: dict, persist: bool = False) -> list[dict]:
    """规则挑问题，不花模型 token。每条都带证据，能被验证。

    persist=False 时**不写状态**：`life.py observe` 是只读诊断命令
    （functest 会跑它），不该因为"看了一眼"就改写静音计时。
    """
    out: list[dict] = []
    out += _H()._finding_mem_waste(facts)
    for builder in (_H()._finding_failed_units, _H()._finding_services_down,
                    _H()._finding_swap_pressure, _H()._finding_task_failures):
        finding = builder(facts)
        if finding:
            out.append(finding)
    # 5b/5c) 组织级：skill 从未用过 / 实现阶段失败率过高
    for builder in (_H()._finding_dead_skills, _H()._finding_unreliable_impl):
        finding = builder()
        if finding:
            out.append(finding)
    # 5d) 静音与自动静音
    out = _H()._apply_mute_filter(out, persist)
    # 5e) 架构自审（若触发，直接结束本轮）
    if _H()._maybe_self_review(out):
        return out
    # 6) 循环停滞（仅健康指标展示）
    stalled = _H()._finding_loop_stalled()
    if stalled:
        out.append(stalled)
    return out
