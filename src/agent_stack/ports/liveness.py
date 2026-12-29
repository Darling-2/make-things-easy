"""流式/会话活跃度判活 —— 区分「正在思考」与「上游挂死」。

为什么需要这一层
----------------
项目自己的 HTTP 客户端全部 `stream=False`（`api_agent.py` / `http.py`），
真正的流式与思考发生在外部 agent CLI 子进程（Hermes / Claude Code / Codex /
mcode）或 Magpie 里。控制面原先只看两件事：`p.wait(timeout=900s)` 与最终
文本。于是：
  · NIM 太忙、一直不吐 token → 干等 900s（15 分钟）才判死；
  · 模型思考时不吐可见文字，但推理块/SSE ping/进度仍在推进 → 若按
    "首 token" 计时会被误杀；
  · 上游发 ping 保活却永远不给输出 → 若只按"任意字节"计时又永不触发切换。

对标 Claude Code / Hermes / LiteLLM v1.114 的成熟口径，把时钟拆开：
  1. **事件级空闲计时器**：收到任意字节/事件（含 reasoning、ping、stderr
     进度）就重置；用于判断链路是否还活着。
  2. **首输出（TTFT）计时器**：只认 text / tool / 可见思考；ping、空事件、
     隐藏推理不算输出（LiteLLM `stream_ttft_timeout` 口径）。
  3. **推理下限（reasoning floor）**：见到推理信号后把空闲容忍放宽到
     reasoning_floor_s（Hermes 按模型 180/240/600s 分档）。
  4. **总时长上限**：墙钟、不因事件重置，防"一直吐字不结束"。

本模块纯标准库、纯函数 + 可注入时钟，不读写磁盘、不发请求、不杀进程；
执行层的看门狗与供给池都消费同一份证据。
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field

TEXT = "text"
REASONING = "reasoning"
TOOL = "tool"
HEARTBEAT = "heartbeat"
EMPTY = "empty"

#: 可见/隐藏推理信号（SSE 与 CLI 输出都兼容，大小写不敏感）
_REASONING_MARKS = (
    "reasoning_content", "reasoning_delta", "thinking_delta",
    '"type": "thinking"', '"type":"thinking"',
    '"type": "reasoning"', '"type":"reasoning"',
    "<think>", "</think>", "thinking...", "reasoning...",
)
_HEARTBEAT_MARKS = (
    "event: ping", '"type": "ping"', '"type":"ping"',
    "keep-alive", "keepalive", ": ping", ": keep-alive",
)
_TOOL_MARKS = (
    "tool_calls", "tool_use", "function_call", "input_json_delta",
    "TOOL_RESULT", "tool_call_id",
)
_TEXT_MARKS = (
    '"content"', '"text_delta"', '"text"', "content_block_delta",
)
_SSE_DATA = re.compile(r"^data\s*:\s*(.*)$", re.M)

#: 按模型名给推理空闲下限（对标 Hermes 分档：180/240/600s；
#: 显式配置优先，未知模型走 DEFAULT_REASONING_FLOOR_S）。
DEFAULT_IDLE_GRACE_S = 120.0
DEFAULT_REASONING_FLOOR_S = 240.0
DEFAULT_TTFT_TIMEOUT_S = 0.0       # 0 = 不设，按事件级空闲看门狗兜
DEFAULT_MAX_LIFETIME_S = 0.0       # 0 = 交给外层总超时

_REASONING_FLOORS = (
    ("deepseek-r", 600.0), ("deepseek-v4", 600.0), ("o1", 600.0),
    ("o3", 600.0), ("gpt-5", 600.0), ("claude-opus", 240.0),
    ("claude-sonnet", 240.0), ("qwen3", 180.0), ("qwen-3", 180.0),
)


def reasoning_floor_for(model: str, *, default: float = DEFAULT_REASONING_FLOOR_S
                        ) -> float:
    """按模型名给推理阶段空闲下限；未知模型用保守默认，配置可覆盖。"""
    m = str(model or "").lower()
    for prefix, floor in _REASONING_FLOORS:
        if prefix in m:
            return floor
    return default


def _classify_choices_frame(obj: dict) -> str:
    """OpenAI 风格 choices 帧：推理 > 工具 > 正文 > 心跳 > 空。"""
    choices = obj.get("choices")
    if not isinstance(choices, list) or not choices:
        return HEARTBEAT
    ch = choices[0] if isinstance(choices[0], dict) else {}
    delta = ch.get("delta") if isinstance(ch.get("delta"), dict) else {}
    msg = ch.get("message") if isinstance(ch.get("message"), dict) else {}
    if (delta.get("reasoning_content") or delta.get("reasoning")
            or delta.get("thinking")):
        return REASONING
    if delta.get("tool_calls") or msg.get("tool_calls"):
        return TOOL
    if delta.get("content") or ch.get("text") or msg.get("content"):
        return TEXT
    if ch.get("finish_reason") or delta.get("role"):
        return HEARTBEAT
    return EMPTY


def _classify_anthropic_frame(obj: dict) -> str:
    """content 是分片数组的 Anthropic 事件帧：推理 > 工具 > 正文 > 空。"""
    kinds = {b.get("type") for b in obj["content"] if isinstance(b, dict)}
    if "thinking" in kinds:
        return REASONING
    if "tool_use" in kinds:
        return TOOL
    if "text" in kinds:
        return TEXT
    return EMPTY


def _classify_delta_frame(obj: dict) -> str:
    """thinking_delta / reasoning / content_block_delta 帧。"""
    d = obj.get("delta") if isinstance(obj.get("delta"), dict) else obj
    if d.get("type") == "thinking_delta" or "thinking" in d:
        return REASONING
    if d.get("type") == "text_delta" or d.get("text"):
        return TEXT
    if d.get("type") == "input_json_delta":
        return TOOL
    return EMPTY


def _classify_json_frame(obj: dict) -> str | None:
    """按 JSON 结构判帧；返回 None 表示不是已知帧类型（交回文本规则）。"""
    if obj.get("type") in ("ping", "heartbeat"):
        return HEARTBEAT
    if "choices" in obj:
        return _classify_choices_frame(obj)
    if "content" in obj and isinstance(obj.get("content"), list):
        return _classify_anthropic_frame(obj)
    if obj.get("type") in ("thinking_delta", "reasoning",
                           "content_block_delta"):
        return _classify_delta_frame(obj)
    if obj.get("type") == "message_delta" or "usage" in obj:
        return HEARTBEAT
    return None

def _classify_text_frame(raw: str, low: str) -> str:
    """非结构化/SSE 文本帧：按心跳 > 推理 > 工具 > 正文的优先级归类。"""
    # SSE 注释帧（": keep-alive\n\n"）与纯 ping 帧
    if any(m in low for m in _HEARTBEAT_MARKS):
        return HEARTBEAT
    stripped_lines = [ln.strip() for ln in low.splitlines()
                      if ln.strip() and not ln.startswith(":")]
    if stripped_lines and all(ln.startswith(":") for ln in low.splitlines()
                              if ln.strip()):
        return HEARTBEAT
    if "[done]" in low:
        return HEARTBEAT
    if any(m in low for m in _REASONING_MARKS):
        return REASONING
    if any(m in low for m in _TOOL_MARKS):
        return TOOL
    if any(m in low for m in _TEXT_MARKS):
        return TEXT
    # 非 JSON 的纯文本增量（CLI 进度除外，仍算活动）
    return TEXT


def classify_chunk(chunk: str | bytes) -> str:
    """把一小段上游输出归类为 text / reasoning / tool / heartbeat / empty。

    判定顺序：心跳 > 推理 > 工具 > 正文 > 空。心跳优先是因为一个 SSE 帧
    可能同时带 `event: ping` 与空 `data`；推理优先于正文是因为 `<think>`
    标签里也会出现 "content" 这种词。
    """
    raw = chunk.decode("utf-8", "replace") if isinstance(chunk, bytes) \
        else str(chunk or "")
    if not raw.strip():
        return EMPTY
    low = raw.lower()
    # JSON 帧优先按结构判：usage-only / 空 choices / 纯 ping 不能算可见输出
    stripped = raw.strip()
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            verdict = _classify_json_frame(obj)
            if verdict is not None:
                return verdict
    return _classify_text_frame(raw, low)

@dataclass
class Activity:
    """一次调用到目前为止的活跃度证据（全部来自真实字节，不猜测）。"""

    started_at: float = field(default_factory=time.monotonic)
    first_event_at: float | None = None
    first_output_at: float | None = None
    last_event_at: float | None = None
    last_kind: str = EMPTY
    bytes_seen: int = 0
    chunks: int = 0
    reasoning_chunks: int = 0
    text_chunks: int = 0
    heartbeat_chunks: int = 0

    def state(self, *, now: float | None = None,
              idle_grace_s: float = DEFAULT_IDLE_GRACE_S,
              reasoning_floor_s: float = DEFAULT_REASONING_FLOOR_S,
              ttft_timeout_s: float = DEFAULT_TTFT_TIMEOUT_S,
              max_lifetime_s: float = DEFAULT_MAX_LIFETIME_S) -> dict:
        """返回 `{state, quiet_s, since_start_s, grace_s, first_output_s}`。

        state:
          · `waiting`    还没收到任何字节（连响应头/首事件都没有）；
          · `waiting_output` 只收到 ping/心跳，尚无可见输出；
          · `thinking`   收到推理信号，正在放宽的推理窗口内；
          · `streaming`  已有可见输出/工具活动，流仍在推进；
          · `stalled`    超过对应空闲窗口没有任何字节；
          · `ttft_timeout` 超过首输出时限且仍无可见输出（ping 不算）；
          · `lifetime_exceeded` 超过总墙钟上限。
        """
        t = float(time.monotonic() if now is None else now)
        quiet = t - (self.last_event_at or self.started_at)
        since = max(0.0, t - self.started_at)
        grace = (reasoning_floor_s if self.reasoning_chunks
                 else idle_grace_s)
        out = {"state": "waiting", "quiet_s": round(max(0.0, quiet), 2),
               "since_start_s": round(since, 2), "grace_s": round(grace, 2),
               "first_output_s": (round(self.first_output_at - self.started_at, 2)
                                  if self.first_output_at is not None else None),
               "last_kind": self.last_kind, "bytes": self.bytes_seen}
        if max_lifetime_s > 0 and since > max_lifetime_s:
            out["state"] = "lifetime_exceeded"
            return out
        if ttft_timeout_s > 0 and self.first_output_at is None \
                and since > ttft_timeout_s:
            out["state"] = "ttft_timeout"
            return out
        if self.first_event_at is None:
            out["state"] = "waiting" if quiet <= grace else "stalled"
            return out
        if quiet > grace:
            out["state"] = "stalled"
        elif self.reasoning_chunks and self.first_output_at is None:
            out["state"] = "thinking"
        elif self.first_output_at is None:
            out["state"] = "waiting_output"
        else:
            out["state"] = "streaming"
        return out


class ActivityMonitor:
    """流式收集器可内嵌的活跃度账本；`feed` 是唯一入口。"""

    def __init__(self, clock=None) -> None:
        self.clock = clock or time.monotonic
        self.activity = Activity(started_at=float(self.clock()))

    def feed(self, chunk: str | bytes, *, now: float | None = None) -> str:
        t = float(self.clock() if now is None else now)
        kind = classify_chunk(chunk)
        a = self.activity
        size = len(chunk) if isinstance(chunk, bytes) \
            else len(str(chunk or "").encode("utf-8"))
        a.bytes_seen += size
        a.chunks += 1
        if a.first_event_at is None:
            a.first_event_at = t
        a.last_event_at = t
        a.last_kind = kind
        if kind == REASONING:
            a.reasoning_chunks += 1
        elif kind == HEARTBEAT:
            a.heartbeat_chunks += 1
        elif kind in (TEXT, TOOL):
            a.text_chunks += 1
            if a.first_output_at is None:
                a.first_output_at = t
        return kind

    def state(self, **kw) -> dict:
        return self.activity.state(now=float(self.clock()), **kw)


__all__ = [
    "TEXT", "REASONING", "TOOL", "HEARTBEAT", "EMPTY",
    "DEFAULT_IDLE_GRACE_S", "DEFAULT_REASONING_FLOOR_S",
    "DEFAULT_TTFT_TIMEOUT_S", "DEFAULT_MAX_LIFETIME_S",
    "reasoning_floor_for", "classify_chunk", "Activity", "ActivityMonitor",
]
