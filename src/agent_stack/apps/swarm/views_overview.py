"""swarm 视图：overview 单面隔离与并行计时助手（自 apps/swarm/views.py 拆出）。

行为与原模块一致；公开/私有名字仍由 apps/swarm/views.py 显式 re-export，
外部调用与测试不感知拆分。
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as _FutureTimeout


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
