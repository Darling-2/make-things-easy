"""diagnostics_checks —— 体检各组的检查函数（从 diagnostics.py 拆出）。"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from agent_stack.runtime.paths import home
from agent_stack.apps.diagnostics_common import (
    AREA_LABEL, AREAS, LEVELS, MAX_EVIDENCE, MAX_LIST, MAX_SAMPLES,
    SEVERITY, STATE_STALE_ERROR_S, STATE_STALE_WARN_S, _age_s, _check,
    _ev, _read_json, _rel, _text,
)


def _bus_phrase() -> str:
    """当前平台的用户服务管理器称呼（文案里不再写死 systemd）。"""
    try:
        from agent_stack.ops import services
        backend = services.backend_name()
    except Exception:  # noqa: BLE001  # noqa: swallow（S3a 未就绪时的 Linux 兜底）
        backend = "systemd"
    return {
        "systemd": "systemd 用户总线",
        "launchd": "launchd 用户服务管理器",
        "taskscheduler": "Windows 任务计划程序",
    }.get(backend, "本机用户服务管理器")


def _svc(action: str, unit: str = "", *, log: bool = False) -> str:
    """平台感知的人工处置/日志命令（只拼提示字符串，不执行）。"""
    try:
        from agent_stack.ops.loopd import service_remedy
        return service_remedy(action, unit, log=log)
    except Exception:  # noqa: BLE001  # noqa: swallow（helper 缺失时的 Linux 兜底文案）
        if log:
            return f"journalctl --user -u {unit} -n 120".strip()
        return f"systemctl --user {action} {unit}".strip()


def _svc_multi(action: str, units: list[str]) -> str:
    return "；".join(_svc(action, u) for u in units if u)


# ── 各组检查 ────────────────────────────────────────────────
def _engine_driver_check(checks: list[dict], EN, open_topics: list[dict]):
    resolved = {}
    try:
        resolved = EN.resolve()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（引擎判定读不到：检查项记 unknown，不猜是谁在开车）
        _check(checks, "engine.driver", "engine", "推进器判定", "unknown",
               f"读不到引擎判定：{type(exc).__name__}: {exc}",
               remedy=f"在目标机器执行 `agent-stack doctor`，确认{_bus_phrase()}可用",
               source="ops/engine.resolve()")
        return None
    level = "error" if resolved.get("degraded") and "同时在跑" in str(resolved.get("why")) else (
        "warn" if resolved.get("degraded") else "ok")
    if resolved.get("running") is None and "无 systemd" in str(resolved.get("why")):
        # 没有用户总线的机器（开发机/容器）不是"引擎坏了"，是判不了。
        level = "unknown"
    _check(checks, "engine.driver", "engine", "推进器唯一", level,
           f"engine={resolved.get('engine')} unit={resolved.get('unit')} "
           f"running={resolved.get('running')}",
           evidence=[_ev("理由", resolved.get("why") or "无异常")],
           remedy=f"只保留一个启用的推进器：`{_svc('disable --now')}` 另一个",
           source="ops/engine.resolve()")
    return resolved


def _engine_lease_check(checks: list[dict], EN, resolved: dict,
                        open_topics: list[dict]) -> None:
    lease_record = {}
    try:
        lease_record = EN.holder() or {}
    except Exception:  # noqa: BLE001  # noqa: swallow（记录不可读不证明无人持锁）
        lease_record = {}
    running = resolved.get("running")
    lease_level = "ok"
    lease_summary = "当前没有未完成主题需要持有推进器租约"
    if running is not True:
        lease_level = "unknown"
        lease_summary = "推进器未运行或无法判定，租约状态不适用（不代表没有别的进程在写）"
    elif lease_record and lease_record.get("loop") not in (
            None, "", resolved.get("engine")):
        lease_level = "warn"
        lease_summary = (f"租约文件记录为 {lease_record.get('loop')}，"
                         f"但判定的推进器是 {resolved.get('engine')}；"
                         "文件记录不证明当前持锁")
    elif lease_record:
        lease_level = "unknown"
        lease_summary = ("读到匹配的租约文件记录，但无法据此确认内核 flock "
                         "当前仍由该推进器持有")
    elif open_topics:
        lease_level = "warn"
        lease_summary = f"有 {len(open_topics)} 个在跑主题，但没有读到租约文件记录"
    _check(checks, "engine.lease", "engine", "推进器租约", lease_level, lease_summary,
           evidence=[_ev("lease_file_record",
                         json.dumps(lease_record, ensure_ascii=False)[:180]
                         if lease_record else "空")],
           paths=[_rel(EN.lease_path())],
           remedy="核对推进器进程及 claim() 结果；loop.lease 文件记录不等价于 flock 状态",
           source="ops/engine.holder() [lease-file record only]")


def _engine_heartbeat_check(checks: list[dict], EN,
                            open_topics: list[dict]) -> None:
    state_file = Path(EN.state_file())
    age = None
    try:
        age = time.time() - state_file.stat().st_mtime
    except OSError:  # noqa: swallow（状态文件还没写=推进器没跑过一轮，下面按 unknown 处理）
        age = None
    heartbeat_age = None
    try:
        heartbeat_age = time.time() - (home() / "heartbeat.json").stat().st_mtime
    except OSError:  # noqa: swallow（心跳文件是可选的，没有就只看状态文件）
        heartbeat_age = None
    if EN.halted().exists():
        _check(checks, "engine.progress", "engine", "推进器心跳", "warn",
               "系统处于急停（HALTED 文件存在），推进器不会继续",
               evidence=[_ev("状态文件", _rel(state_file))],
               paths=[_rel(EN.halted())],
               remedy="确认现场后删除 `~/life/HALTED`；不要在原因不明时恢复",
               source="ops/engine.halted()")
    elif age is None and heartbeat_age is None:
        _check(checks, "engine.progress", "engine", "推进器心跳", "unknown",
               "还没读到状态文件或心跳文件（可能从未启动过一轮）",
               paths=[_rel(state_file)],
               remedy=f"启动 `{_svc('start', 'agent-flow')}` 后观察该文件是否出现",
               source="ops/engine.state_file()")
    elif not open_topics:
        _check(checks, "engine.progress", "engine", "推进器心跳", "ok",
               f"当前没有在跑主题（最近状态写入 {int(age or heartbeat_age or 0)}s 前）",
               source="ops/engine.state_file()")
    else:
        worst = min(x for x in (age, heartbeat_age) if x is not None)
        level = ("error" if worst >= STATE_STALE_ERROR_S else
                 "warn" if worst >= STATE_STALE_WARN_S else "ok")
        _check(checks, "engine.progress", "engine", "推进器心跳", level,
               f"有 {len(open_topics)} 个在跑主题，最近状态写入 {int(worst)}s 前",
               evidence=[_ev("state_file_age_s", None if age is None else int(age)),
                         _ev("heartbeat_age_s", None if heartbeat_age is None else int(heartbeat_age))],
               paths=[_rel(state_file)],
               remedy=f"看 `{_svc('', 'agent-flow', log=True)}` 是否在推进；"
                      "若进程已死先看退出码，不要直接重启掩盖原因",
               source="ops/engine.state_file() + ~/life/heartbeat.json")


def _engine_checks(checks: list[dict], topics: list[dict]) -> None:
    from agent_stack.ops import engine as EN

    open_topics = [t for t in topics if t.get("open")]
    resolved = _engine_driver_check(checks, EN, open_topics)
    if resolved is None:
        return
    _engine_lease_check(checks, EN, resolved, open_topics)
    _engine_heartbeat_check(checks, EN, open_topics)
    _deploy_check(checks, EN, resolved)


def _deploy_check(checks: list[dict], EN, resolved: dict) -> None:
    """跑着的进程是不是新代码——"部署 ≠ 生效"的唯一证据。"""
    units = [resolved.get("unit") or "", "agent-dashboard.service"]
    rows, worst, compared = [], "ok", False
    for unit in [u for u in units if u]:
        try:
            row = EN.running_stale(unit)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（单测/非 systemd 环境：该单元记 unknown）
            rows.append(_ev(unit, f"读不到：{type(exc).__name__}"))
            worst = max(worst, "unknown", key=lambda x: SEVERITY[x])
            continue
        state = str(row.get("state") or "unknown")
        rows.append(_ev(unit, f"{state}｜{row.get('msg') or ''}"))
        if state in ("current", "stale"):
            compared = True
        if state == "stale":
            worst = "warn"
        elif state == "unknown" and worst == "ok":
            worst = "unknown"
    if worst == "ok" and not compared:
        worst = "unknown"
    _check(checks, "engine.deploy", "engine", "部署新鲜度", worst,
           "运行中的进程与磁盘代码一致" if worst == "ok" else
           ("磁盘代码比进程新，跑的是旧代码" if worst == "warn" else
            (f"没有可作为{_bus_phrase()}比较的进程（不等于部署是新的）" if not compared
             else "无法判定进程代码新旧")),
           evidence=rows,
           remedy=f"`{_svc_multi('restart', ['agent-flow', 'agent-dashboard'])}` 后复查 doctor 的 running_stale",
           source="ops/engine.running_stale()")


def _service_loop_check(checks: list[dict], EN, open_topics: list[dict],
                        states: dict) -> None:
    expected = EN.loop_unit()
    want = states.get(expected)
    level = "ok" if want is True else ("warn" if want is False and not open_topics else
                                        "error" if want is False else "unknown")
    _check(checks, "services.loop", "services", "推进器服务", level,
           f"{expected} = {'active' if want is True else 'inactive' if want is False else 'unknown'}"
           + (f"（{len(open_topics)} 个在跑主题）" if open_topics else ""),
           evidence=[_ev(u.removesuffix(".service"), s) for u, s in states.items()],
           remedy=f"`{_svc('start', expected)}`；先看 `{_svc('', expected, log=True)}` 的退出原因",
           source="ops/engine.is_active()")


def _service_support_check(checks: list[dict], states: dict) -> None:
    support = {u: states.get(u) for u in ("agent-supervisor.service", "agent-dashboard.service")}
    bad = [u for u, v in support.items() if v is False]
    unknown = [u for u, v in support.items() if v is None]
    level = "warn" if bad else ("unknown" if unknown and len(unknown) == len(support) else "ok")
    _check(checks, "services.support", "services", "看门狗与控制台", level,
           ("全部在跑" if not bad else "未运行：" + "、".join(u.removesuffix('.service') for u in bad)),
           evidence=[_ev(u.removesuffix(".service"), v) for u, v in support.items()],
           remedy=f"`{_svc_multi('restart', ['agent-supervisor', 'agent-dashboard'])}`"
                  "（看门狗 / 本页）",
           source="ops/engine.is_active()")


def _service_checks(checks: list[dict], topics: list[dict]) -> None:
    from agent_stack.ops import engine as EN

    if not EN.has_bus():
        _check(checks, "services.loop", "services", "推进器服务", "unknown",
               f"{_bus_phrase()}不可用：无法判定服务存活（不代表没在跑）",
               remedy=f"在目标机执行 `{_svc('status', 'agent-flow')}`；"
                      "或先运行 `agent-stack doctor` 确认服务后端",
               source="ops/engine.has_bus()")
        return
    open_topics = [t for t in topics if t.get("open")]
    states = {}
    for unit in (*EN.LOOP_UNITS, "agent-supervisor.service", "agent-dashboard.service"):
        try:
            states[unit] = EN.is_active(unit)
        except Exception:  # noqa: BLE001  # noqa: swallow（单个单元查不到=unknown，不把它算成 inactive）
            states[unit] = None
    _service_loop_check(checks, EN, open_topics, states)
    _service_support_check(checks, states)


def _transcript_meta(t: dict) -> dict:
    """取主题的转录统计块；缺失/非 dict 时回退空 dict。"""
    return t.get("transcripts") or {}


def _transcript_bad_evidence(t: dict) -> dict:
    tx = _transcript_meta(t)
    return _ev(t["name"],
               f"坏行 {tx['bad']} / {tx['lines']}"
               f"　样例 {tx.get('samples') or ''}")


def _transcript_drift_evidence(t: dict) -> dict:
    tx = _transcript_meta(t)
    return _ev(t["name"], f"漂移 {tx['schema']} / {tx['lines']}")


def _transcript_totals(topics: list[dict]):
    """汇总可解析文件数、行数与是否存在尾部窗口截断标记。"""
    files = sum(_transcript_meta(t).get("files") or 0 for t in topics)
    lines = sum(_transcript_meta(t).get("lines") or 0 for t in topics)
    partial = any(_transcript_meta(t).get("partial") for t in topics)
    return files, lines, partial


def _transcript_integrity_check(checks: list[dict], topics: list[dict]) -> None:
    bad = [t for t in topics if _transcript_meta(t).get("bad")]
    drift = [t for t in topics if _transcript_meta(t).get("schema")]
    if bad:
        _check(checks, "transcripts.integrity", "transcripts", "转录完整性", "warn",
               f"{len(bad)} 个主题有坏转录行（扫描窗口内）",
               evidence=[_transcript_bad_evidence(t) for t in bad],
               topics=[t["name"] for t in bad],
               remedy="坏行说明那一轮对话丢了；对照 captures 与 provider 账本核对",
               source="~/topics/*/transcripts/*.jsonl")
    elif drift:
        _check(checks, "transcripts.integrity", "transcripts", "转录完整性", "warn",
               f"{len(drift)} 个主题的转录行缺少 kind/role（结构漂移）",
               evidence=[_transcript_drift_evidence(t) for t in drift],
               topics=[t["name"] for t in drift],
               remedy="查 transcripts.record() 的调用方是否绕过了统一入口",
               source="~/topics/*/transcripts/*.jsonl")
    else:
        files, lines, partial = _transcript_totals(topics)
        _check(checks, "transcripts.integrity", "transcripts", "转录完整性", "ok",
               f"{files} 个转录文件、{lines} 行可解析"
               + ("（尾部窗口，更早的行未参与统计）" if partial else ""),
               source="~/topics/*/transcripts/*.jsonl")


def _transcript_coverage_check(checks: list[dict], topics: list[dict]) -> None:
    # 会话账存在但完全没有转录：可能全是薄调用，也可能转录写入失败。
    # 两者都不下结论，只把"对不上"摆出来。
    mismatch = []
    for t in topics:
        slots = t.get("session_slots")
        files = (t.get("transcripts") or {}).get("files")
        if slots and files == 0:
            mismatch.append(t["name"])
    if mismatch:
        _check(checks, "transcripts.coverage", "transcripts", "会话账与转录覆盖", "warn",
               f"{len(mismatch)} 个主题有会话槽但没有任何转录文件",
               evidence=[_ev("主题", n) for n in mismatch],
               topics=mismatch,
               remedy="可能是薄调用（正常）或转录写入失败；打开项目追踪核对最后一轮会话",
               source="sessions.json ↔ transcripts/*.jsonl")
    else:
        _check(checks, "transcripts.coverage", "transcripts", "会话账与转录覆盖", "ok",
               "没有『有会话无转录』的主题", source="sessions.json ↔ transcripts/*.jsonl")


def _transcript_checks(checks: list[dict], topics: list[dict]) -> None:
    _transcript_integrity_check(checks, topics)
    _transcript_coverage_check(checks, topics)


def _state_interventions_check(checks: list[dict], topics: list[dict]) -> None:
    open_iv = [(t["name"], (t.get("units") or {}).get("open_interventions") or 0)
               for t in topics
               if (t.get("units") or {}).get("open_interventions")]
    if open_iv:
        _check(checks, "state.interventions", "state", "待处理人工介入", "warn",
               f"{sum(n for _, n in open_iv)} 条介入请求尚未完成",
               evidence=[_ev(t, f"{n} 条") for t, n in open_iv],
               topics=[t for t, _ in open_iv],
               remedy="在项目页打开对应 Unit 的介入抽屉，确认是刚提交还是卡在恢复阶段",
               source="nodes/*/interventions/*/request.json")
    else:
        _check(checks, "state.interventions", "state", "待处理人工介入", "ok",
               "没有未完成的介入请求", source="nodes/*/interventions/*/request.json")


def _state_escalations_check(checks: list[dict], topics: list[dict]) -> None:
    open_esc = [(t["name"], (t.get("units") or {}).get("open_escalations") or 0)
                for t in topics
                if (t.get("units") or {}).get("open_escalations")]
    if open_esc:
        _check(checks, "state.escalations", "state", "未决升级", "warn",
               f"{sum(n for _, n in open_esc)} 条升级等待裁决",
               evidence=[_ev(t, f"{n} 条") for t, n in open_esc],
               topics=[t for t, _ in open_esc],
               remedy="在项目页的升级面板选择重开或保持失败；放着会一直占着该支",
               source="nodes/*/escalations/*.json")
    else:
        _check(checks, "state.escalations", "state", "未决升级", "ok",
               "没有未决升级", source="nodes/*/escalations/*.json")


def _state_needs_human_check(checks: list[dict]) -> None:
    try:
        from agent_stack.apps.needs_human import needs_human
        nh = needs_human(limit=5)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（待人工账读不到：检查项 unknown，不写 0）
        _check(checks, "state.needs_human", "state", "待人工清单", "unknown",
               f"读不到 ~/life/needs-human.jsonl：{type(exc).__name__}: {exc}",
               remedy="核对 life 目录权限", source="~/life/needs-human.jsonl")
        return
    count = nh.get("count")
    items = nh.get("items") or []
    if count is None:
        _check(checks, "state.needs_human", "state", "待人工清单", "unknown",
               f"待人工账读不出来：{nh.get('unreadable') or '未知原因'}",
               paths=[_rel(home() / "life" / "needs-human.jsonl")],
               remedy="核对文件权限与 JSON 行",
               source="~/life/needs-human.jsonl")
    elif count > 0:
        _check(checks, "state.needs_human", "state", "待人工清单", "warn",
               f"{count} 条待人工（系统在等人出手）",
               evidence=[_ev(x.get("topic") or x.get("kind") or "?",
                             f"{x.get('problem') or ''} {x.get('needs') or ''}") for x in items],
               paths=[_rel(home() / "life" / "needs-human.jsonl")],
               remedy="在总览页逐条处理；处理后账本会写 resolved，计数应下降",
               source="~/life/needs-human.jsonl")
    else:
        _check(checks, "state.needs_human", "state", "待人工清单", "ok",
               "没有待人工项", source="~/life/needs-human.jsonl")


def _state_checks(checks: list[dict], topics: list[dict]) -> None:
    _state_interventions_check(checks, topics)
    _state_escalations_check(checks, topics)
    _state_needs_human_check(checks)


def _capacity_memory_check(checks: list[dict], resources: dict, CAP) -> None:
    avail = resources.get("mem_avail_mb")
    mem_source = str(resources.get("mem_source") or "platform_resources")
    if avail is None:
        reason = str(resources.get("mem_unknown_reason") or "平台未返回可用内存")
        _check(checks, "capacity.memory", "capacity", "可用内存", "unknown",
               f"内存遥测不可用：{reason}；容量层按保守 1 路处理",
               remedy="检查平台资源接口；本页不拿 0 冒充实测，也不按内存充足放行",
               source=mem_source)
    elif avail <= CAP.MEM_RESERVE_MB:
        _check(checks, "capacity.memory", "capacity", "可用内存", "error",
               f"可用 {avail}MB ≤ 保留线 {CAP.MEM_RESERVE_MB}MB，准入会拒绝新会话",
               remedy="先停掉最重的会话/服务；不要调低保留线来绕过内存闸",
               source=mem_source)
    elif avail <= CAP.MEM_RESERVE_MB * 2:
        _check(checks, "capacity.memory", "capacity", "可用内存", "warn",
               f"可用 {avail}MB，接近保留线 {CAP.MEM_RESERVE_MB}MB",
               remedy="观察是否有会话泄漏；必要时暂停低优先级主题",
               source=mem_source)
    else:
        _check(checks, "capacity.memory", "capacity", "可用内存", "ok",
               f"可用 {avail}MB / 共 {resources.get('mem_total_mb')}MB",
               source=mem_source)


def _capacity_slots_check(checks: list[dict], snap: dict) -> None:
    if snap.get("error"):
        _check(checks, "capacity.slots", "capacity", "会话槽", "unknown",
               f"准入快照读不到：{snap['error']}",
               remedy="确认 runtime.capacity 已加载；准入失败会让引擎停摆",
               source="runtime/capacity.admission_snapshot()")
        return
    active = snap.get("active")
    budget = snap.get("budget")
    waiters = snap.get("waiters")
    if waiters:
        level = "warn"
    elif budget == 0:
        level = "warn"
    else:
        level = "ok"
    _check(checks, "capacity.slots", "capacity", "会话槽", level,
           f"活跃 {active} / 槽总量 {budget}｜等待 {waiters}｜"
           f"单会话 {snap.get('session_mb')}MB（{snap.get('session_why')}）",
           evidence=[_ev("设计上限", f"{snap.get('design_budget_mb')}MB"),
                     _ev("硬件额度", f"{snap.get('hardware_allowance_mb')}MB"),
                     _ev("保险丝", snap.get("configured_ceiling")),
                     _ev("API", f"{snap.get('api', {}).get('state')} "
                                f"{snap.get('api', {}).get('reason') or ''}")],
           remedy="等待者不为 0 说明槽被占满；看活跃会话是否真的在干活，别急着调高上限",
           source="runtime/capacity.admission_snapshot()")


def _capacity_disk_check(checks: list[dict], disk: dict) -> None:
    free = disk.get("free_gb")
    if free is None:
        _check(checks, "capacity.disk", "capacity", "磁盘余量", "unknown",
               "读不到磁盘用量", remedy="在目标机执行 `df -h`", source="shutil.disk_usage")
    elif free < 0.2:
        _check(checks, "capacity.disk", "capacity", "磁盘余量", "error",
               f"{disk.get('root')} 仅剩 {free}GB",
               remedy="先清 __pycache__/旧 releases/日志；磁盘满会让所有账本写入失败",
               source="shutil.disk_usage")
    elif free < 1:
        _check(checks, "capacity.disk", "capacity", "磁盘余量", "warn",
               f"{disk.get('root')} 剩余 {free}GB",
               remedy="安排清理备份与旧发布包", source="shutil.disk_usage")
    else:
        _check(checks, "capacity.disk", "capacity", "磁盘余量", "ok",
               f"{disk.get('root')} 剩余 {free}GB / {disk.get('total_gb')}GB",
               source="shutil.disk_usage")


def _capacity_api_check(checks: list[dict], api: dict) -> None:
    state = str(api.get("state") or "unknown")
    if state == "saturated":
        _check(checks, "capacity.api", "capacity", "模型 API 压力", "warn",
               f"API 饱和（score={api.get('score')}）：准入不放新槽",
               evidence=[_ev("理由", api.get("reason") or "")],
               remedy="看网关路由/额度；已有会话继续，恢复后自动回填",
               source="capacity.api_pressure()")
    elif state == "clear":
        _check(checks, "capacity.api", "capacity", "模型 API 压力", "ok",
               "API 未饱和", source="capacity.api_pressure()")
    else:
        _check(checks, "capacity.api", "capacity", "模型 API 压力", "unknown",
               f"API 压力判不了（{api.get('reason') or '未接入观测'}）",
               remedy="确认 gateways.model 已把 api_pressure 读者接入 runtime",
               source="capacity.api_pressure()")


def _capacity_cpu_check(checks: list[dict], resources: dict, CAP) -> None:
    cpu = resources.get("cpu_pct")
    cpu_source = str(resources.get("cpu_source") or "platform_resources")
    if cpu is None:
        reason = str(resources.get("cpu_unknown_reason") or "平台未返回 CPU 计数")
        _check(checks, "capacity.cpu", "capacity", "整机 CPU", "unknown",
               f"CPU 遥测不可用：{reason}；容量层按保守 1 路处理",
               remedy="检查平台资源接口；Linux 可执行 `top -bn1 | head`，"
                      "Windows 可检查 GetSystemTimes 调用",
               source=cpu_source)
    elif cpu >= CAP.CPU_LIMIT_PCT:
        _check(checks, "capacity.cpu", "capacity", "整机 CPU", "warn",
               f"CPU {cpu}% ≥ {CAP.CPU_LIMIT_PCT:.0f}%，不再新增会话",
               remedy="等 CPU 回落；不要为了看起来在跑强行加并发",
               source=cpu_source)
    else:
        _check(checks, "capacity.cpu", "capacity", "整机 CPU", "ok",
               f"CPU {cpu}%", source=cpu_source)


def _capacity_model_check(checks: list[dict]) -> None:
    llm_dir = home() / ".hermes" / "state" / "llm"
    if not (llm_dir / "calls.jsonl").is_file() and not (llm_dir / "calls.1.jsonl").is_file():
        # 账本文件不存在时不要去调 usage.today()：它的 STORE.path() 会顺手
        # 建出 ~/.hermes/state/llm，而诊断承诺只读。没有账本就是"还没调用"。
        _check(checks, "capacity.model", "capacity", "今日模型调用", "ok",
               "还没有调用账本（今天尚无模型调用）",
               paths=[_rel(llm_dir)], source="~/.hermes/state/llm/calls.jsonl")
        return
    try:
        from agent_stack.gateways.model import usage as U
        today = U.today()
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（调用账本读不到：检查项 unknown，不写"今天没调用"）
        _check(checks, "capacity.model", "capacity", "今日模型调用", "unknown",
               f"调用账本读不到：{type(exc).__name__}: {exc}",
               remedy="核对 ~/.hermes/state/llm/calls.jsonl 与权限",
               source="gateways/model/usage.today()")
        return
    calls = today.get("calls")
    fail = today.get("fail")
    if calls is None:
        _check(checks, "capacity.model", "capacity", "今日模型调用", "unknown",
               "调用账本还没有可读数据",
               remedy="确认模型网关会把每次调用写入 calls.jsonl",
               source="gateways/model/usage.today()")
    elif not calls:
        _check(checks, "capacity.model", "capacity", "今日模型调用", "ok",
               "今天还没有模型调用", source="gateways/model/usage.today()")
    elif isinstance(fail, int) and fail / calls >= 0.3:
        _check(checks, "capacity.model", "capacity", "今日模型调用", "warn",
               f"今日 {calls} 次调用，失败 {fail} 次（{fail / calls:.0%}）",
               remedy="看网关路由与额度；失败率高时上游多半在限流或不可用",
               source="gateways/model/usage.today()")
    else:
        _check(checks, "capacity.model", "capacity", "今日模型调用", "ok",
               f"今日 {calls} 次，失败 {fail}", source="gateways/model/usage.today()")


def _capacity_checks(checks: list[dict], resources: dict) -> None:
    from agent_stack.runtime import capacity as CAP

    _capacity_memory_check(checks, resources, CAP)
    snap = resources.get("sessions") or {}
    _capacity_slots_check(checks, snap)
    _capacity_disk_check(checks, resources.get("disk") or {})
    _capacity_api_check(checks, snap.get("api") or {})
    _capacity_cpu_check(checks, resources, CAP)
    _capacity_model_check(checks)


def _config_checks(checks: list[dict]) -> None:
    try:
        from agent_stack import limits as L
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（配置层 import 失败：检查项 unknown，不编"配置正常"）
        _check(checks, "config.limits", "config", "面板配置", "unknown",
               f"limits 模块不可用：{type(exc).__name__}: {exc}",
               remedy="确认安装完整（src/agent_stack/limits.py 存在）",
               source="agent_stack.limits")
        return
    path = Path(L.LIMITS_FILE)
    if not path.is_file():
        _check(checks, "config.limits", "config", "面板配置", "unknown",
               "config/limits.json 尚未生成：下一轮会用出厂默认值",
               paths=[_rel(path)],
               remedy="在设置页保存一次生成（仓库内 config/limits.json 是出厂基线，无 example 副本）",
               source="config/limits.json")
        return
    data, err = _read_json(path)
    if err:
        _check(checks, "config.limits", "config", "面板配置", "error",
               f"limits.json 读不出来：{err}",
               paths=[_rel(path)],
               remedy="恢复上一版 limits.json；坏配置会被静默退回出厂值，看起来却没生效",
               source="config/limits.json")
        return
    _check(checks, "config.limits", "config", "面板配置", "ok",
           f"mode={data.get('mode') or '?'} saved_at={data.get('_saved_at') or '?'}",
           paths=[_rel(path)],
           source="config/limits.json")


def _ledger_phase_counts(topics: list[dict]):
    by_phase: dict[str, int] = {}
    by_unit_phase: dict[str, int] = {}
    for t in topics:
        phase = str(t.get("phase") or "?")
        by_phase[phase] = by_phase.get(phase, 0) + 1
        units = t.get("units") or {}
        for phase_u, n in (units.get("by_phase") or {}).items():
            by_unit_phase[phase_u] = by_unit_phase.get(phase_u, 0) + int(n)
    return by_phase, by_unit_phase


def _sum_topic_metric(topics: list[dict], group: str, field: str) -> int:
    total = 0
    for t in topics:
        section = t.get(group) or {}
        total += section.get(field) or 0
    return total


def _ledger_summary(topics: list[dict], scope: dict) -> dict:
    by_phase, by_unit_phase = _ledger_phase_counts(topics)
    open_count = 0
    for t in topics:
        if t.get("open"):
            open_count += 1
    return {
        "topics": int(scope.get("total") or len(topics)),
        "scanned_topics": len(topics),
        "open": open_count,
        "by_phase": by_phase,
        "units": sum(int(n) for n in by_unit_phase.values()),
        "units_by_phase": by_unit_phase,
        "event_lines": _sum_topic_metric(topics, "events", "lines"),
        "event_bad": _sum_topic_metric(topics, "events", "bad"),
        "transcript_files": _sum_topic_metric(topics, "transcripts", "files"),
        "transcript_lines": _sum_topic_metric(topics, "transcripts", "lines"),
        "transcript_bad": _sum_topic_metric(topics, "transcripts", "bad"),
        "scan": scope,
    }
