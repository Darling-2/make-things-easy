"""OpenAI 兼容 SSE 流式响应读取与聚合 —— 让直连/Magpie 路径也能事件级判活。

为什么必须有它
--------------
此前 `api_agent` 与 `gateway._Client` 都是 `stream=False`：整个回答在最后
一次性返回，中间模型挂住、429 被网关消化、思考很久不出字，调用方只能等
到总超时（600s）。于是"NIM 忙到一直没 token 输出"在直连/Magpie 路径上
根本无法提前发现——CLI 子进程侧已有看门狗，这一侧却是盲区。

本模块把 SSE 响应在**读取的同时**聚合：
  · 任意 SSE 事件（含 `ping` 注释、`reasoning_content` 增量）更新活跃度；
  · 超过事件级空闲窗口（推理信号存在时用推理下限）→ 主动断开并如实报
    `no response / stalled`（`failure.classify` 归 UNRESPONSIVE）；
  · 可见输出（content / tool_calls / 可见 text）单独记 TTFT，可设
    `ttft_timeout_s`（LiteLLM `stream_ttft_timeout` 口径）；
  · 流结束聚合回与非流式完全同形的 `{model, choices, usage}`，上层
    `openai_content` / `_parse` 无需感知流式差异。

零第三方依赖；线程只读一条连接，主循环负责看门狗与聚合；异常一律
fail-closed 成 `(None, error)`，绝不把半截流当成功。
"""
from __future__ import annotations

import json
import queue
import socket
import threading
import time

from agent_stack.ports import liveness as _LIVE

MAX_STREAM_BYTES = 16 * 1024 * 1024


def _abort(resp) -> None:
    """主动断开流：直接 shutdown 底层 socket，解除读线程的阻塞读。

    为什么不能只 `resp.close()`：读线程正阻塞在 `resp.readline()` 持着
    BufferedReader 锁，主线程 `close()` 会等锁直到对端超时（实测 4s）。
    先 shutdown 让 recv 立刻返回，读线程退出后再 close 才不阻塞。
    """
    sock = None
    try:
        sock = resp.fp.raw._sock  # http.client.HTTPResponse 的真实套接字
    except Exception:  # noqa: BLE001  # noqa: swallow（非标准响应对象没有该内部属性）
        sock = None
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:  # noqa: swallow（已断开/已关闭的 socket 无需再 shutdown）
            pass
        try:
            sock.close()
        except OSError:  # noqa: swallow（关闭失败由上下文释放兜底）
            pass
    # 让后续 HTTPResponse.close()（read_sse 的 finally、调用方 with 退出）
    # 不再去拿读线程仍持有的 BufferedReader 锁：Windows 上 shutdown 未必
    # 唤醒阻塞 recv，close() 会一直等对端断开（实测 4s），"早断"失效。
    try:
        if getattr(resp, "fp", None) is not None:
            resp.fp = None
    except Exception:  # noqa: BLE001  # noqa: swallow（非标准响应对象不允许写属性）
        pass


def _now(clock) -> float:
    return float((clock or time.monotonic)())


def _append_tool_calls(state: dict, deltas) -> None:
    for d in deltas or []:
        if not isinstance(d, dict):
            continue
        idx = d.get("index")
        if idx is None:
            idx = 0
        slot = state["tool_calls"].setdefault(
            idx, {"id": "", "type": "function",
                  "function": {"name": "", "arguments": ""}})
        if d.get("id"):
            slot["id"] = str(d["id"])
        if d.get("type"):
            slot["type"] = str(d["type"])
        fn = d.get("function") if isinstance(d.get("function"), dict) else {}
        if fn.get("name"):
            nm = str(fn["name"])
            # 部分网关会一次给全名、部分逐字给；只有前缀不同才拼接
            if not slot["function"]["name"] or not nm.startswith(
                    slot["function"]["name"]):
                slot["function"]["name"] += nm
        if fn.get("arguments"):
            slot["function"]["arguments"] += str(fn["arguments"])


def _finalize(state: dict) -> tuple[dict | None, str]:
    content = "".join(state["content"])
    tools = [state["tool_calls"][k] for k in sorted(state["tool_calls"])]
    message: dict = {"role": "assistant", "content": content}
    if tools:
        message["tool_calls"] = tools
    if not content.strip() and not tools:
        return None, "EMPTY: 流式响应结束但没有任何可见输出（finished_reason=" \
                     f"{state['finish'] or '无'}）"
    data = {
        "id": state.get("id") or "",
        "model": state.get("model") or "",
        "choices": [{"message": message,
                     "finish_reason": state["finish"] or "stop"}],
        "usage": state.get("usage") or {},
    }
    return data, ""


def _sse_cleanup(resp, pump, aborted: bool) -> None:
    if aborted:
        _abort(resp)
        # Windows 上 shutdown 不保证唤醒阻塞在 recv 的读线程；此时
        # resp.close() 会等读线程持有的 BufferedReader 锁直到对端
        # 断开（实测 4s，远晚于事件级早断窗口）。底层 socket 已由
        # _abort 关闭，daemon 读线程会随对端断开退出——不等它，
        # 否则"早断"在 Windows 上退化成等满整段静默。
        pump.join(timeout=0.2)
    if not aborted or not pump.is_alive():
        try:
            resp.close()
        except Exception:  # noqa: BLE001  # noqa: swallow（关闭已断连接失败无可挽回）
            pass


def _sse_watchdog_error(now: float, started: float, last_activity: float, *,
                        deadline: float | None, ttft_timeout_s: float,
                        stall_s: float, reasoning_floor_s: float,
                        monitor) -> tuple[str, str] | None:
    """流式读的超时/静默/首输出看门狗；触发时返回 (error, reason)。"""
    if deadline is not None and now > deadline:
        return ("no response: 流式请求超出总时限（timed out）", "deadline")
    quiet = now - last_activity
    if stall_s and stall_s > 0:
        grace = reasoning_floor_s if monitor.activity.reasoning_chunks \
            else stall_s
        if quiet > grace:
            return (
                f"no response: 流式响应静默 {quiet:.1f}s（stalled，"
                f"无任何事件，grace={grace:g}s）", "stalled")
    if ttft_timeout_s and ttft_timeout_s > 0 \
            and monitor.activity.first_output_at is None \
            and now - started > ttft_timeout_s:
        return (
            f"no first token: 首输出超过 {ttft_timeout_s:g}s"
            "（timed out，仅心跳/隐藏推理不算输出）", "ttft_timeout")
    return None


def _record_chunk_meta(chunk: dict, state: dict) -> None:
    """累积模型名、请求 id、usage 等块级元字段。"""
    if chunk.get("model"):
        state["model"] = str(chunk["model"])
    if chunk.get("id"):
        state["id"] = str(chunk["id"])
    if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
        state["usage"] = chunk["usage"]


def _accumulate_choice_delta(ch: dict, state: dict) -> None:
    """累积首个 choice 的 finish_reason、正文/推理内容与工具调用。"""
    if ch.get("finish_reason"):
        state["finish"] = str(ch["finish_reason"])
    delta = ch.get("delta") if isinstance(ch.get("delta"), dict) else {}
    if isinstance(delta.get("content"), str):
        state["content"].append(delta["content"])
    if isinstance(delta.get("reasoning_content"), str):
        state["reasoning"].append(delta["reasoning_content"])
    if isinstance(delta.get("reasoning"), str):
        state["reasoning"].append(delta["reasoning"])
    _append_tool_calls(state, delta.get("tool_calls"))


def _sse_process_line(line: str, now: float, monitor, state: dict,
                      finished: dict) -> tuple[str, str] | None:
    """处理一行 SSE；返回 None=继续，("", "done")=流正常结束，或 (err, reason)。"""
    if not line:
        return None
    if line.startswith(":"):
        monitor.feed(": " + line.lstrip(":").strip(), now=now)
        return None
    if not line.startswith("data:"):
        # event: ping 等非 data 帧也算活动
        monitor.feed(line, now=now)
        return None
    body = line[5:].strip()
    if body == "[DONE]":
        finished["clean"] = True
        return ("", "done")
    monitor.feed(body, now=now)
    try:
        chunk = json.loads(body)
    except ValueError:  # noqa: swallow（坏 JSON 帧跳过，保住流里其它有效帧）
        return None
    if not isinstance(chunk, dict):
        return None
    if chunk.get("error"):
        return (
            f"HTTP 200 流内错误：{str(chunk.get('error'))[:300]}",
            "stream_error")
    _record_chunk_meta(chunk, state)
    choices = chunk.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    ch = choices[0] if isinstance(choices[0], dict) else {}
    _accumulate_choice_delta(ch, state)
    return None


def read_sse(resp, *, stall_s: float = 0.0,
             ttft_timeout_s: float = 0.0,
             reasoning_floor_s: float = _LIVE.DEFAULT_REASONING_FLOOR_S,
             deadline: float | None = None,
             max_bytes: int = MAX_STREAM_BYTES,
             clock=None) -> tuple[dict | None, str, dict]:
    """读一条 `text/event-stream` 响应并聚合为 OpenAI 非流式形状。

    返回 `(data|None, error, meta)`；`meta` 含 `activity` 证据
    （`first_activity_s` / `first_output_s` / `chunks` / `reasoning_chunks`
    / `bytes` / `state`）供账本与供给池消费。
    """
    clk = clock or time.monotonic
    started = _now(clk)
    monitor = _LIVE.ActivityMonitor(clock=clk)
    state: dict = {"content": [], "reasoning": [], "tool_calls": {},
                   "finish": "", "model": "", "usage": {}, "id": ""}
    q: queue.Queue = queue.Queue()
    bytes_seen = {"n": 0}

    def _pump() -> None:
        try:
            for raw in resp:
                bytes_seen["n"] += len(raw) if isinstance(raw, (bytes, bytearray)) \
                    else len(str(raw).encode("utf-8"))
                if bytes_seen["n"] > max_bytes:
                    q.put(("error", f"流式响应超过 {max_bytes} 字节上限"))
                    return
                line = raw.decode("utf-8", "replace") if isinstance(
                    raw, (bytes, bytearray)) else str(raw)
                q.put(("line", line))
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（连接中断要变成明确错误给上层）
            q.put(("error", f"HTTP 流读取失败：{type(exc).__name__}: {exc}"))
        finally:
            q.put(("eof", None))

    pump = threading.Thread(target=_pump, daemon=True)
    pump.start()
    last_activity = started
    poll = 0.2 if (stall_s and stall_s > 0) else 0.5
    finished = {"clean": False}

    def _fail(err: str, reason: str):
        _abort(resp)
        return None, err, _meta(reason)

    def _meta(reason: str = "") -> dict:
        a = monitor.activity
        st = a.state(now=_now(clk), idle_grace_s=stall_s or 1e9,
                     reasoning_floor_s=reasoning_floor_s,
                     ttft_timeout_s=0.0)
        return {"stream": True,
                "first_activity_s": (round(a.first_event_at - a.started_at, 2)
                                     if a.first_event_at is not None else None),
                "first_output_s": (round(a.first_output_at - a.started_at, 2)
                                   if a.first_output_at is not None else None),
                "reasoning_chunks": a.reasoning_chunks,
                "heartbeat_chunks": a.heartbeat_chunks,
                "chunks": a.chunks, "bytes": bytes_seen["n"],
                "state": st.get("state"), "abort": reason}

    try:
        while True:
            now = _now(clk)
            watchdog = _sse_watchdog_error(
                now, started, last_activity, deadline=deadline,
                ttft_timeout_s=ttft_timeout_s, stall_s=stall_s,
                reasoning_floor_s=reasoning_floor_s, monitor=monitor)
            if watchdog is not None:
                return _fail(*watchdog)
            try:
                kind, payload = q.get(timeout=poll)
            except queue.Empty:  # noqa: swallow（轮询间隔无新帧，回到循环做看门狗检查）
                continue
            if kind == "eof":
                finished["clean"] = True
                break
            if kind == "error":
                return _fail(str(payload), "error")
            now = _now(clk)
            last_activity = now
            outcome = _sse_process_line(
                str(payload).strip(), now, monitor, state, finished)
            if outcome is None:
                continue
            err, reason = outcome
            if reason == "done":
                break
            return _fail(err, reason)
    finally:
        _sse_cleanup(resp, pump, not finished["clean"])

    data, err = _finalize(state)
    meta = _meta("")
    if err:
        return None, err, meta
    return data, "", meta


__all__ = ["read_sse", "MAX_STREAM_BYTES"]
