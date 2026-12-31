"""swarm 视图：overview 组装（单面隔离/并行计时/swarm_overview，自 apps/swarm/views.py 拆出）。

行为与原模块一致；公开/私有名字仍由 apps/swarm/views.py 显式 re-export，
外部调用与测试不感知拆分。
"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as _FutureTimeout
from pathlib import Path

from agent_stack.apps.swarm.views_common import (
    ORCA_QUERY_ENV, _TRUTHY, TopicStore)
from agent_stack.apps.swarm.views_contract import (
    OVERVIEW_SCHEMA_VERSION, _FACE_KEYS)


_VIEWS = None


def _bind_views(module) -> None:
    """Bind ``apps.swarm.views`` so overview reads patched face functions."""
    global _VIEWS
    _VIEWS = module


def _views_module():
    if _VIEWS is None:
        raise RuntimeError(
            "views_overview 未绑定 views 模块；请经 agent_stack.apps.swarm.views 调用")
    return _VIEWS


def _run_face(key: str, fn, *, skipped: bool = False) -> tuple:
    """单面计时+隔离：异常降级该面，不拖垮其余面。

    降级形状与各面既有「读不到」口径对齐：ok=False + error
    （类型名 + redact 脱敏截断消息，防异常文本带出 endpoint/
    密钥原文）+ why 同文（topology 卡读 why）+ source 明说
    是隔离降级；计数键缺席，dashboard 写未知不写假 0。
    只兜 Exception：KeyboardInterrupt/SystemExit 是进程级
    信号，吞掉会让停机/中断失效，必须上抛。
    """
    started = time.perf_counter()
    try:
        value = fn()
    except Exception as exc:  # noqa: swallow（单面隔离降级，error 明说不静默）
        from agent_stack.ports.obslog import redact
        error = f"{type(exc).__name__}: {redact(str(exc))[:300]}"
        value = {"ok": False, "error": error, "why": error,
                 "source": f"swarm_overview 单面隔离：{key} 面投影"
                           "异常，该面计数未知，其余面照常"}
        ok = False
    else:
        ok = True
        error = ""
    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
    return value, {"elapsed_ms": elapsed_ms, "ok": ok,
                   "skipped": skipped, "timed_out": False,
                   "error": error}

def _run_faces_parallel(specs, skipped_keys, workers, timeout_ms):
    """十五面进有界线程池：单面超时截断明说，结果按面序组装。

    超时口径：每面自并行阶段开始起 timeout_ms 内须完成（含
    排队等待——池宽有界，排队本身就是慢，截断明说不假装跑过）。
    收集恒按 specs 面序：先完成慢面不挡已完成面（result 对已
    完成 future 立即返回），failed 序与完成序无关。超时面降级
    形状同 _run_face 异常面（ok=False + error/why/source、
    计数缺席），meta 面 timed_out=True、elapsed_ms 为实际等到
    截断的墙钟。线程不可强杀：已在跑的超时面后台跑完结果
    丢弃（各面只读），未启动的取消；shutdown(wait=False) 让
    overview 按时返回，进程退出时解释器仍会等残余线程收尾。
    KeyboardInterrupt/SystemExit 自 future 上抛不吞。
    """
    results: dict = {}
    started = time.perf_counter()
    deadline = started + timeout_ms / 1000
    executor = ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="swarm-overview")
    futures = {key: executor.submit(_run_face, key, fn)
               for key, fn in specs if key not in skipped_keys}
    try:
        for key, fn in specs:
            if key in skipped_keys:
                results[key] = _run_face(key, fn, skipped=True)
                continue
            remaining = deadline - time.perf_counter()
            try:
                results[key] = futures[key].result(
                    timeout=max(remaining, 0.0))
            except _FutureTimeout:  # noqa: swallow（单面超时截断降级，error 明说不静默）
                cancelled = futures[key].cancel()
                fate = ("未启动已取消" if cancelled else
                        "后台线程仍在跑（线程不可强杀），结果丢弃")
                error = (f"TimeoutError: {key} 面投影超过 "
                         f"{timeout_ms} ms 已截断（{fate}）")
                value = {"ok": False, "error": error, "why": error,
                         "source": f"swarm_overview 并行投影：{key} 面"
                                   "单面超时截断，该面计数未知，"
                                   "其余面照常"}
                elapsed_ms = round(
                    (time.perf_counter() - started) * 1000, 3)
                results[key] = (value, {
                    "elapsed_ms": elapsed_ms, "ok": False,
                    "skipped": False, "timed_out": True,
                    "error": error})
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    return results


# ── 汇总入口 ─────────────────────────────────────────────────────────

_META_SOURCE = ("swarm_overview 逐面计时（第五十二批，本机串行"
                "投影实测，非端到端延迟）")

PARALLEL_ENV = "AGENT_STACK_CONSOLE_PARALLEL"
PARALLEL_WORKERS_ENV = "AGENT_STACK_CONSOLE_PARALLEL_WORKERS"
PARALLEL_TIMEOUT_ENV = "AGENT_STACK_CONSOLE_PARALLEL_TIMEOUT_MS"
_PARALLEL_DEFAULT_WORKERS = 4
_PARALLEL_DEFAULT_TIMEOUT_MS = 5000
_PARALLEL_MAX_TIMEOUT_MS = 60000


def _parallel_config(env: dict, parallel, workers, timeout_ms):
    """并行开关/池宽/单面超时解析：参数优先于 env，写错回默认明说。

    返回 (enabled, workers, timeout_ms, config_error)。workers
    上限面数（再宽无面可跑）、下限 1；timeout_ms 10..60000。
    越界/非数不静默钳制：回默认值并在 config_error 明说原值，
    与 doctor 阈值口径一致。串行时 workers/timeout 仍解析上报
    （meta 明示生效口径），但不建线程池。
    """
    errors = []
    if parallel is None:
        enabled = str(env.get(PARALLEL_ENV) or "").strip().lower() \
            in _TRUTHY
    else:
        enabled = bool(parallel)

    def _num(raw, default, lo, hi, label):
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return default
        try:
            value = float(raw)
        except (TypeError, ValueError):  # noqa: swallow（配置写错回默认，config_error 明说）
            errors.append(f"{label}={raw!r} 非数，回默认 {default}")
            return default
        if value != int(value) or not lo <= value <= hi:
            errors.append(
                f"{label}={raw!r} 超出 {lo}..{hi}，回默认 {default}")
            return default
        return int(value)

    eff_workers = _num(
        workers if workers is not None else env.get(PARALLEL_WORKERS_ENV),
        _PARALLEL_DEFAULT_WORKERS, 1, len(_FACE_KEYS), "workers")
    eff_timeout = _num(
        timeout_ms if timeout_ms is not None
        else env.get(PARALLEL_TIMEOUT_ENV),
        _PARALLEL_DEFAULT_TIMEOUT_MS, 10, _PARALLEL_MAX_TIMEOUT_MS,
        "timeout_ms")
    return enabled, eff_workers, eff_timeout, "；".join(errors)

def _overview_probe_default(dep_env: dict, orca_enabled,
                            orca_driver) -> bool:
    query_enabled = orca_enabled if orca_enabled is not None else \
        str(dep_env.get(ORCA_QUERY_ENV) or "").strip().lower() in _TRUTHY
    return bool(query_enabled and orca_driver is None)


def _overview_source(enabled: bool, workers: int, timeout_ms) -> str:
    """meta.source：串行固定说明，并行时带 workers/超时口径。"""
    if not enabled:
        return _META_SOURCE
    return ("swarm_overview 逐面计时（第五十三批，本机并行投影实测，"
            f"workers={workers}，单面超时 {timeout_ms} ms 截断明说，"
            "非端到端延迟）")


def _build_overview_meta(faces: dict, *, enabled: bool, workers: int,
                         timeout_ms, config_error, wall_ms: float) -> dict:
    """从各面结果汇总失败/超时/最慢面与串行/并行计时 meta。"""
    failed = [k for k in _FACE_KEYS if not faces[k]["ok"]]
    timed_out = [k for k in _FACE_KEYS if faces[k]["timed_out"]]
    ran = [k for k in _FACE_KEYS if not faces[k]["skipped"]]
    slowest = max(ran, key=lambda k: faces[k]["elapsed_ms"]) if ran else None
    return {
        "face_count": len(_FACE_KEYS),
        "ok_count": len(_FACE_KEYS) - len(failed),
        "failed_faces": failed,
        "timed_out_faces": timed_out,
        "mode": "parallel" if enabled else "serial",
        "workers": workers if enabled else 1,
        "timeout_ms": timeout_ms if enabled else None,
        "parallel_config_error": config_error,
        "total_elapsed_ms": round(
            sum(faces[k]["elapsed_ms"] for k in _FACE_KEYS), 3),
        "wall_elapsed_ms": wall_ms,
        "slowest_face": slowest,
        "faces": faces,
        "source": _overview_source(enabled, workers, timeout_ms),
    }


def swarm_overview(store: TopicStore | None = None, name: str = "",
                   *, life: Path | None = None,
                   a2a_push_path: Path | str | None = None,
                   trigger_ledger_path: Path | str | None = None,
                   session_db_path: Path | str | None = None,
                   dependencies_env: dict | None = None,
                   gateway_config_dir: Path | str | None = None,
                   doctor_history_dir: Path | str | None = None,
                   doctor_export_dir: Path | str | None = None,
                   doctor_export_scan_limit: int | None = None,
                   handoff_queue_root: Path | str | None = None,
                   dependency_probe_orca_version: bool | None = None,
                   orca_enabled: bool | None = None,
                   orca_driver=None, orca_opts: dict | None = None,
                   orca_cwd=None,
                   parallel: bool | None = None,
                   parallel_workers: int | None = None,
                   parallel_timeout_ms: int | None = None) -> dict:
    """控制台 swarm 面一页数据。name 给了才带单 topic 拓扑。

    orca 面默认随 AGENT_STACK_ORCA_CONSOLE_QUERY 开关：关时
    orca_tasks 不调 CLI，依赖面也不跑 Orca --version（版本
    写未探测/未知）；开关开且未注入测试 driver 时依赖面才
    探测版本（Hermes 跟随同一开关）。dependencies_env 可
    整包注入（测试 hermetic，不偷读真 env），同包 env 也
    喂 gateway 面与 doctor 历史面（存档目录与告警阈值
    AGENT_STACK_CONSOLE_ALERT_WORSENED_STEPS /
    AGENT_STACK_CONSOLE_ALERT_ERROR_STREAK 同包读，
    第六十一批；env 写错告警写未知不回默认冒充）；
    gateway_config_dir 注入配置目录
    （providers/agents/life/runtime.json 同目录口径）；
    doctor_history_dir 注入存档目录覆盖 env；
    doctor_export_dir 注入趋势导出扫描目录（第六十二批，
    缺省 env AGENT_STACK_DOCTOR_EXPORT_DIR 同包读、再缺省
    与存档目录同扫，导出状态进 doctor_history.exports）；
    doctor_export_scan_limit 封顶导出验头文件数（第六十
    三批，默认 EXPORT_SCAN_LIMIT=100，超限只验最近窗口
    并 truncated 明说；第六十四批起默认 None=未给，
    参数 > env AGENT_STACK_CONSOLE_EXPORT_SCAN_LIMIT
    同包读 > 默认 100，env 写错导出计数未知明说）；
    dependency_probe_orca_version 显式给值时覆盖上述推导；
    handoff_queue_root 注入通信队列根（第六十七批，缺省
    env AGENT_STACK_QUEUE / AGENT_STACK_COMM_FLOWS 同包读，
    handoff 面方向分布与拒绝复核口径见 handoff_ledger）。

    十五面逐面计时+错误隔离（第五十二批起，第五十七批扩
    doctor 历史面、第六十七批扩 handoff 面）：单面异常只
    降级该面（见 _run_face），
    顶层 meta 给每面 elapsed_ms/ok/skipped/error、失败面
    清单、最慢面与串行总耗时；未选主题 topology 不跑
    （skipped=True、值 None 旧口径不变，不计入最慢面）。
    meta 不是数据面，是投影自述。

    并行投影（第五十三批）：parallel=None 时读 env 包
    AGENT_STACK_CONSOLE_PARALLEL（与 dependencies_env 同包，
    注入时保 hermetic），默认关=串行旧口径；开时有界线程池
    （parallel_workers/AGENT_STACK_CONSOLE_PARALLEL_WORKERS，
    默认 4）+ 单面超时截断（parallel_timeout_ms/
    AGENT_STACK_CONSOLE_PARALLEL_TIMEOUT_MS，默认 5000 ms，
    串行时不截断）。meta.mode 明示 serial/parallel，
    wall_elapsed_ms 是整页墙钟、total_elapsed_ms 是各面耗时
    和；超时面进 failed_faces 与 timed_out_faces 并明说。

    顶层首键 schema_version（第五十四批，当前 1）：JSON
    契约版本，同版本只做加法，口径见模块头；消费方校验
    用 validate_overview。
    """
    # 面函数经注入的 views 模块动态取：测试 monkeypatch SV.panel_summary 等
    # 改的是 views 命名空间，组装必须看得见，不能绑死本模块导入时的引用。
    # 绑定由 views.py 在文件尾完成，避免模块级反向导入成环。
    _V = _views_module()
    store = store or TopicStore()
    dep_env = dict(os.environ) if dependencies_env is None \
        else dict(dependencies_env)
    if dependency_probe_orca_version is None:
        dependency_probe_orca_version = _overview_probe_default(
            dep_env, orca_enabled, orca_driver)
    enabled, workers, timeout_ms, config_error = _parallel_config(
        dep_env, parallel, parallel_workers, parallel_timeout_ms)

    def face_store():
        # 并行时 store 面各用独立 TopicStore（同 root）：list()
        # 会写实例 corrupt_topics，共享实例跨线程竞态；串行
        # 旧口径用注入实例本身。
        return TopicStore(store.root) if enabled else store

    specs = [
        ("gates", lambda: _V.pending_gates(life=life)),
        ("tool_approvals", lambda: _V.pending_tool_approvals(life=life)),
        ("panel", lambda: _V.panel_summary(face_store(), name)),
        ("triggers", lambda: _V.triggers_view(
            face_store(), ledger_path=trigger_ledger_path)),
        ("a2a", lambda: _V.a2a_delegations(face_store(), name)),
        ("a2a_push", lambda: _V.a2a_push_events(path=a2a_push_path)),
        ("guardrails", lambda: _V.guardrail_summary(face_store(), name)),
        ("audit", lambda: _V.audit_ledger(life=life)),
        ("session", lambda: _V.session_items_view(path=session_db_path)),
        ("dependencies", lambda: _V.dependencies_view(
            dep_env,
            probe_orca_version=dependency_probe_orca_version,
            config_dir=gateway_config_dir)),
        ("gateway", lambda: _V.gateway_view(
            dep_env, config_dir=gateway_config_dir)),
        ("doctor_history", lambda: _V.doctor_history_view(
            dep_env, history_dir=doctor_history_dir,
            export_dir=doctor_export_dir,
            export_scan_limit=doctor_export_scan_limit)),
        ("handoff", lambda: _V.handoff_ledger(
            face_store(), name, queue_root=handoff_queue_root,
            env=None if dependencies_env is None else dep_env)),
        ("orca", lambda: _V.orca_tasks(
            enabled=orca_enabled, driver=orca_driver,
            opts=orca_opts, cwd=orca_cwd)),
        ("topology", lambda: _V.unit_topology(face_store(), name)
         if name else None),
    ]
    skipped_keys = {"topology"} if not name else set()
    wall_started = time.perf_counter()
    if enabled:
        results = _run_faces_parallel(
            specs, skipped_keys, workers, timeout_ms)
    else:
        results = {key: _run_face(key, fn, skipped=key in skipped_keys)
                   for key, fn in specs}
    wall_ms = round((time.perf_counter() - wall_started) * 1000, 3)
    # 契约版本首键（第五十四批，同 doctor snapshot）：消费方
    # 先看 schema_version 再读面，遗留/新版形状不硬读。
    out: dict = {"schema_version": OVERVIEW_SCHEMA_VERSION}
    faces: dict = {}
    for key in _FACE_KEYS:
        out[key], faces[key] = results[key]
    out["meta"] = _build_overview_meta(
        faces, enabled=enabled, workers=workers, timeout_ms=timeout_ms,
        config_error=config_error, wall_ms=wall_ms)
    return out
