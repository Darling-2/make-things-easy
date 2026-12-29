"""api 壳自有会话压缩 —— 只在默认 agent（`api_agent`）里启用，默认关。

为什么需要它
------------
CLI / Hermes 壳的会话压缩由外部运行时自己做；`api` 壳把完整消息历史放在
`ApiAgent` 进程内，长工具循环会把窗口撑爆。这里补的是**壳自己的**压缩：
不依赖外部会话库、不改 CLI 壳行为，默认 `AGENT_STACK_SESSION_COMPRESS=off`，
关着时与接线前逐字节一致（`meta` 也不多键）。

借来的策略（Hermes 双阈值 + 冷却阶梯）
--------------------------------------
1. **双阈值**：主压缩 50%（占窗口估算 token），网关/入口卫生 85% 安全网；
   到主阈值先做免费动作，到卫生线即使冷却中也必须修剪。
2. **先修剪旧工具结果（免费）再调辅助模型**：旧的 `role=tool` 与文本协议
   `TOOL_RESULT` 消息内容换成占位符，保留最近若干条；消息本身一条不删。
3. **结构化摘要**：头部保留系统提示，中间旧段交给摘要器，尾部保留最近
   20 条（工具调用与结果成对，不切开）。摘要预算按窗口比例
   `clamp(window * 5%, 2000, 10000)`；摘要模型窗口小于主模型时跳过。
4. **失败冷却阶梯**：60s → 300s → 900s，按 (endpoint, model) 持久化；
   摘要失败/超时/空回复**绝不丢消息**——返回修剪后的消息并进入冷却。
5. **角色合法**：压缩后相邻同角色非 tool 消息合并，摘要不制造连续 user。

token 账本：摘要调用自己的用量单独记 `meta.session_compress.summary_*`，
主调用的 `input_tokens/output_tokens` 口径不变。

边界
----
纯逻辑 + 注入的 `summarizer` 可离线测试；`maybe_compress` 永不抛异常
（内部兜底返回原消息并冷却）。不读写会话库，不依赖外部运行时。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Callable

from agent_stack.gateways.model import failure as MF
from agent_stack.ports.state import JsonState
from agent_stack.runtime.paths import life_dir

ENV_ENABLED = "AGENT_STACK_SESSION_COMPRESS"
ENV_WINDOW = "AGENT_STACK_SESSION_WINDOW"
ENV_STATE_DIR = "AGENT_STACK_SESSION_COMPRESS_STATE_DIR"

DEFAULT_WINDOW = 131072
MAIN_THRESHOLD = 0.50
HYGIENE_THRESHOLD = 0.85
PROTECT_TAIL = 20
SUMMARY_RATIO = 0.05
SUMMARY_MIN_TOKENS = 2000
SUMMARY_MAX_TOKENS = 10000
COOLDOWN_LADDER = (60, 300, 900)
#: 窗口小于这个数时连摘要预算下限（2000）都装不下：明确跳过，不硬压。
MIN_WINDOW = 4000
TRIM_PLACEHOLDER = "[已修剪的旧工具结果，原始内容见同轮转录]"
SUMMARY_PREFIX = "[会话压缩摘要]\n"

_CJK = re.compile(r"[\u3400-\u9fff\u3000-\u303f\uff00-\uffef]")


def enabled(explicit: bool | None = None) -> bool:
    """开关：显式参数优先（驱动配置），否则看环境变量（默认关）。"""
    if isinstance(explicit, bool):
        return explicit
    return os.environ.get(ENV_ENABLED, "").strip().lower() in (
        "1", "on", "true", "yes")


def window_from_env(default: int = DEFAULT_WINDOW) -> int:
    raw = os.environ.get(ENV_WINDOW, "").strip()
    try:
        value = int(raw)
    except ValueError:  # noqa: swallow（env 写坏 = 用默认窗口，不挡调用）
        return default
    return value if value > 0 else default


def state_dir() -> Path:
    raw = os.environ.get(ENV_STATE_DIR, "").strip()
    if raw:
        return Path(raw).expanduser()
    return life_dir() / "session-compress"


def estimate_tokens(text: str) -> int:
    """确定性 token 估算（无外部 tokenizer）：CJK 每字 1，其余每 4 字符 1。"""
    s = str(text or "")
    if not s:
        return 0
    cjk = len(_CJK.findall(s))
    other = len(s) - cjk
    return cjk + (other + 3) // 4


def summary_budget(window: int) -> int:
    """摘要输出预算：窗口的 5%，夹在 [2000, 10000]。"""
    ratio = int(max(0, int(window)) * SUMMARY_RATIO)
    return max(SUMMARY_MIN_TOKENS, min(SUMMARY_MAX_TOKENS, ratio))


def is_context_overflow(status: int, error: str) -> bool:
    """上游报上下文/请求体超长（413 或具体措辞），不是模型故障。"""
    return MF.classify(str(error or ""), status=int(status or 0)) \
        .should_compress


def _content_str(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") in (
                    "text", "output_text"):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts)
    if content is None:
        return ""
    return str(content)


def _message_text(message: dict) -> str:
    parts = [_content_str(message.get("content"))]
    calls = message.get("tool_calls")
    if calls:
        try:
            parts.append(json.dumps(calls, ensure_ascii=False))
        except (TypeError, ValueError):  # noqa: swallow（不可序列化的工具参数只是少算 token，不影响压缩）
            parts.append(str(calls))
    return "\n".join(p for p in parts if p)


def message_tokens(message: dict) -> int:
    if not isinstance(message, dict):
        return 0
    # 每条消息的角色/封装开销按 4 token 计，避免低估消息头。
    return 4 + estimate_tokens(_message_text(message))


def estimate_messages(messages: list[dict]) -> int:
    return sum(message_tokens(m) for m in messages or [] if isinstance(m, dict))


def _is_tool_result(message: dict) -> bool:
    role = str(message.get("role") or "")
    if role == "tool":
        return True
    if role == "user":
        return _content_str(message.get("content")).startswith("TOOL_RESULT ")
    return False


def trim_tool_results(messages: list[dict], *,
                      keep_recent: int = 4) -> tuple[list[dict], int]:
    """把旧工具结果内容换成占位符（免费动作；消息条数不变、一条不删）。

    只保留最近 `keep_recent` 条工具结果原文；更早的（哪怕落在尾部保护
    窗口里）一律换占位符——否则一条 8000 字的工具输出就能把短会话撑爆。
    """
    eligible = [i for i, m in enumerate(messages)
                if isinstance(m, dict) and _is_tool_result(m)
                and len(_content_str(m.get("content")))
                > len(TRIM_PLACEHOLDER) + 16]
    keep = max(0, int(keep_recent))
    target = set(eligible[:-keep] if keep else eligible)
    if not target:
        return list(messages), 0
    out: list[dict] = []
    trimmed = 0
    for i, message in enumerate(messages):
        if i in target:
            copy = dict(message)
            copy["content"] = TRIM_PLACEHOLDER
            out.append(copy)
            trimmed += 1
        else:
            out.append(message)
    return out, trimmed


def merge_adjacent(messages: list[dict]) -> list[dict]:
    """相邻同角色（非 tool、无 tool_calls）消息合并，保证角色序列合法。"""
    out: list[dict] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if (out and role == out[-1].get("role") and role != "tool"
                and not message.get("tool_calls")
                and not out[-1].get("tool_calls")):
            merged = dict(out[-1])
            left = _content_str(merged.get("content"))
            right = _content_str(message.get("content"))
            merged["content"] = (
                (left + "\n\n" + right).strip() if left else right)
            out[-1] = merged
        else:
            out.append(message)
    return out


def _summary_request(messages: list[dict], window: int) -> list[dict]:
    max_chars = max(2000, int(max(1, window) * 0.5 * 4))
    lines: list[str] = []
    for message in messages:
        role = str(message.get("role") or "?")
        text = _message_text(message)
        if message.get("tool_calls"):
            text += "\n[tool_calls]"
        lines.append(f"### {role}\n{text}")
    transcript = "\n\n".join(lines)
    if len(transcript) > max_chars:
        transcript = "…（较早内容已截断）\n" + transcript[-max_chars:]
    system = ("你是会话压缩器。把下面的历史对话压缩成结构化摘要，必须保留："
              "目标与约束；已完成事项与证据；关键事实、决定与数字；"
              "未决问题与下一步；涉及的文件与工具线索。不要编造，不要省略失败信息。")
    return [{"role": "system", "content": system},
            {"role": "user", "content": transcript}]


def _compose(head: list[dict], summary: str, tail: list[dict]) -> list[dict]:
    """头部系统提示 + 摘要 + 受保护尾部；摘要不制造连续同角色。"""
    block = SUMMARY_PREFIX + str(summary or "").strip()
    tail_copy = [dict(m) for m in tail if isinstance(m, dict)]
    if tail_copy and tail_copy[0].get("role") == "user":
        first = dict(tail_copy[0])
        first["content"] = block + "\n\n" + _content_str(first.get("content"))
        tail_copy[0] = first
        out = list(head) + tail_copy
    else:
        out = list(head) + [{"role": "user", "content": block}] + tail_copy
    return merge_adjacent(out)


def _state_key(endpoint: str, model: str) -> str:
    raw = f"{endpoint}\0{model}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


class SessionCompressor:
    """单个 (endpoint, model) 的会话压缩器。`summarizer(request, max_tokens)->str`。"""

    def __init__(self, *, endpoint: str = "", model: str = "",
                 window: int = DEFAULT_WINDOW,
                 summarizer: Callable[[list[dict], int], str] | None = None,
                 summary_window: int | None = None,
                 state_root: Path | str | None = None,
                 now: Callable[[], float] | None = None,
                 main_threshold: float = MAIN_THRESHOLD,
                 hygiene_threshold: float = HYGIENE_THRESHOLD,
                 protect_tail: int = PROTECT_TAIL) -> None:
        self.endpoint = str(endpoint or "")
        self.model = str(model or "")
        self.window = max(1, int(window or DEFAULT_WINDOW))
        self.summarizer = summarizer
        self.summary_window = (int(summary_window)
                               if summary_window else None)
        self.main_threshold = float(main_threshold)
        self.hygiene_threshold = float(hygiene_threshold)
        self.protect_tail = max(1, int(protect_tail))
        self._now = now or time.time
        self._state_root = (Path(state_root) if state_root
                            else state_dir())
        self._state_name = f"{_state_key(self.endpoint, self.model)}.json"
        self._state = self._load_state()
        self.compressions = 0
        self.trims = 0
        self.skips = 0
        self.failures = 0
        self.summary_input_tokens = 0
        self.summary_output_tokens = 0
        self.events: list[dict] = []
        self.last_reason = ""
        self._cooldown_until = float(self._state.get("until") or 0)

    # ── 冷却状态（按 key 持久化） ────────────────────────────
    def _port(self) -> JsonState:
        return JsonState(self._state_root)

    def _load_state(self) -> dict:
        data = self._port().read(self._state_name, {})
        return data if isinstance(data, dict) else {}

    def _save_state(self, data: dict) -> bool:
        try:
            return bool(self._port().write(self._state_name, data))
        except OSError:  # noqa: swallow（冷却状态落盘失败：内存冷却仍生效，不中断主调用）
            return False

    def cooldown_until(self) -> float:
        return self._cooldown_until

    def _in_cooldown(self, now: float) -> bool:
        return self._cooldown_until > now

    def _record_failure(self, reason: str, now: float) -> dict:
        prev = int(self._state.get("failures") or 0)
        failures = prev + 1
        step = min(failures - 1, len(COOLDOWN_LADDER) - 1)
        wait = COOLDOWN_LADDER[step]
        state = {"failures": failures, "until": now + wait,
                 "cooldown_s": wait, "last_reason": str(reason)[:200],
                 "updated_at": now}
        persisted = self._save_state(state)
        self._state = state
        self._cooldown_until = float(state["until"])
        self.failures += 1
        return {"failures": failures, "cooldown_s": wait,
                "cooldown_until": self._cooldown_until,
                "persisted": persisted}

    def _reset_failure(self, now: float) -> None:
        state = {"failures": 0, "until": 0, "cooldown_s": 0,
                 "last_reason": "", "updated_at": now}
        self._save_state(state)
        self._state = state
        self._cooldown_until = 0.0

    # ── 主入口 ──────────────────────────────────────────────
    def maybe_compress(self, messages: list[dict], *,
                       force_hygiene: bool = False
                       ) -> tuple[list[dict], dict | None]:
        """超阈值就压缩。返回 (消息列表, 事件)；未触发返回 (原列表, None)。"""
        try:
            return self._maybe_compress(messages, force_hygiene=force_hygiene)
        except Exception as exc:  # noqa: BLE001（压缩自身故障不得丢消息/中断主调用）
            now = float(self._now())
            info = self._record_failure(f"internal:{type(exc).__name__}", now)
            event = {"action": "skip", "reason": "internal_error",
                     "error": f"{type(exc).__name__}: {exc}"[:200],
                     "changed": False, **info}
            self.skips += 1
            self.last_reason = "internal_error"
            self.events.append(event)
            return list(messages), event

    def _trim_stage(self, original: list[dict], tokens: int, ratio: float,
                    hygiene: bool, force_hygiene: bool):
        trimmed, n_trim = trim_tool_results(
            original, keep_recent=2 if hygiene else 4)
        after_trim = estimate_messages(trimmed)
        trim_ratio = after_trim / max(1, self.window)
        base_event = {"before": tokens, "after_trim": after_trim,
                      "trimmed": n_trim, "ratio": round(ratio, 3),
                      "hygiene": hygiene}
        if n_trim:
            self.trims += 1
        # ② 修剪后已回到阈值内：免费收工，不调摘要模型。
        # 上游明确报上下文超长（force_hygiene）时不走这条：即使估算没到
        # 卫生线也要真的摘要一次，否则重试还是同一份超长请求。
        if hygiene and not force_hygiene:
            if trim_ratio < self.hygiene_threshold:
                event = {"action": "trim", "reason": "below_hygiene",
                         "changed": bool(n_trim), **base_event}
                self.last_reason = "trimmed"
                self.events.append(event)
                return trimmed, n_trim, after_trim, base_event, event
        elif not hygiene and trim_ratio < self.main_threshold:
            event = {"action": "trim", "reason": "below_main",
                     "changed": bool(n_trim), **base_event}
            self.last_reason = "trimmed"
            self.events.append(event)
            return trimmed, n_trim, after_trim, base_event, event
        return trimmed, n_trim, after_trim, base_event, None

    def _unavailable_event(self, now: float, n_trim: int,
                           base_event: dict) -> dict | None:
        # ③ 冷却中：主阈值不再调模型；卫生线也只剩免费修剪。
        if self._in_cooldown(now):
            event = {"action": "trim" if n_trim else "skip",
                     "reason": "cooldown",
                     "cooldown_until": self._cooldown_until,
                     "changed": bool(n_trim), **base_event}
            self.skips += 1
            self.last_reason = "cooldown"
            self.events.append(event)
            return event
        # ④ 摘要模型窗口必须 ≥ 主模型；没有摘要器则只能修剪。
        if self.summarizer is None:
            event = {"action": "trim" if n_trim else "skip",
                     "reason": "no_summarizer", "changed": bool(n_trim),
                     **base_event}
            self.skips += 1
            self.last_reason = "no_summarizer"
            self.events.append(event)
            return event
        if self.summary_window is not None \
                and self.summary_window < self.window:
            event = {"action": "trim" if n_trim else "skip",
                     "reason": "summary_model_window_too_small",
                     "summary_window": self.summary_window,
                     "changed": bool(n_trim), **base_event}
            self.skips += 1
            self.last_reason = "summary_model_window_too_small"
            self.events.append(event)
            return event
        return None

    def _summary_split(self, trimmed: list[dict], force_hygiene: bool):
        # ⑤ 切分：头部系统提示 + 待摘要中段 + 受保护尾部（工具调用成对）。
        head_len = 0
        while head_len < len(trimmed) \
                and str(trimmed[head_len].get("role") or "") == "system":
            head_len += 1
        protect = self.protect_tail
        if force_hygiene:
            # 上游已经报超长：尾部保护不能把整段会话都罩住（否则永远无段可压）。
            protect = min(protect, max(2, len(trimmed) // 2))
        tail_start = max(head_len, len(trimmed) - protect)
        # 尾部保护最多 20 条，但不能自己撑爆窗口：超过窗口 40% 就从
        # 前端收缩（保留至少最后 1 条），否则永远没有可摘要的中段。
        max_tail = max(1, int(self.window * 0.4))
        while tail_start < len(trimmed) - 1 \
                and estimate_messages(trimmed[tail_start:]) > max_tail:
            tail_start += 1
        while tail_start > head_len \
                and str(trimmed[tail_start].get("role") or "") == "tool":
            tail_start -= 1
        if tail_start <= head_len:
            return None, None, None, "tail_only", {}
        head = trimmed[:head_len]
        middle = trimmed[head_len:tail_start]
        tail = trimmed[tail_start:]
        tail_tokens = estimate_messages(tail)
        if tail_tokens >= int(self.window * 0.9):
            return head, middle, tail, "tail_too_large", {
                "tail_tokens": tail_tokens}
        return head, middle, tail, "", {}

    def _request_summary(self, request: str, budget: int, now: float,
                         n_trim: int, base_event: dict):
        # ⑥ 调摘要器（失败不丢消息，进冷却阶梯）。
        try:
            summary = self.summarizer(request, budget)
        except Exception as exc:  # noqa: BLE001（摘要器失败/超时：原消息保留，进冷却）
            info = self._record_failure(
                f"summarizer:{type(exc).__name__}", now)
            event = {"action": "trim" if n_trim else "skip",
                     "reason": "summary_failed",
                     "error": f"{type(exc).__name__}: {exc}"[:200],
                     "changed": bool(n_trim), **base_event, **info}
            self.last_reason = "summary_failed"
            self.events.append(event)
            return "", event
        text = str(summary or "").strip() if isinstance(summary, str) else ""
        if not text:
            info = self._record_failure("summarizer:empty", now)
            event = {"action": "trim" if n_trim else "skip",
                     "reason": "summary_empty", "changed": bool(n_trim),
                     **base_event, **info}
            self.last_reason = "summary_empty"
            self.events.append(event)
            return "", event
        return text, None

    def _maybe_compress(self, messages: list[dict], *,
                        force_hygiene: bool) -> tuple[list[dict], dict | None]:
        original = list(messages or [])
        now = float(self._now())
        tokens = estimate_messages(original)
        ratio = tokens / max(1, self.window)
        if not force_hygiene and ratio < self.main_threshold:
            return original, None
        hygiene = bool(force_hygiene or ratio >= self.hygiene_threshold)

        def _skip(reason: str, *, changed: bool = False,
                  extra: dict | None = None) -> tuple[list[dict], dict]:
            event = {"action": "skip", "reason": reason,
                     "before": tokens, "after": tokens,
                     "ratio": round(ratio, 3), "hygiene": hygiene,
                     "changed": changed, **(extra or {})}
            self.skips += 1
            self.last_reason = reason
            self.events.append(event)
            return original, event

        if self.window < MIN_WINDOW:
            return _skip("window_too_small")
        if not original:
            return _skip("empty")

        # ① 免费动作：先修剪旧工具结果（保留最近若干条；卫生线更狠）。
        trimmed, n_trim, after_trim, base_event, trim_event = self._trim_stage(
            original, tokens, ratio, hygiene, force_hygiene)
        if trim_event is not None:
            return trimmed, trim_event

        unavailable = self._unavailable_event(now, n_trim, base_event)
        if unavailable is not None:
            return trimmed, unavailable

        head, middle, tail, split_reason, extra = self._summary_split(
            trimmed, force_hygiene)
        if split_reason:
            return _skip(split_reason, changed=bool(n_trim),
                         extra={**base_event, **extra})

        budget = summary_budget(self.window)
        request = _summary_request(head + middle, self.window)
        text, fail_event = self._request_summary(
            request, budget, now, n_trim, base_event)
        if fail_event is not None:
            return trimmed, fail_event

        merged = _compose(head, text, tail)
        after = estimate_messages(merged)
        self._reset_failure(now)
        self.compressions += 1
        event = {"action": "summarize", "reason": "ok",
                 "changed": True, "before": tokens, "after": after,
                 "after_trim": after_trim, "trimmed": n_trim,
                 "middle_messages": len(middle), "tail_messages": len(tail),
                 "head_messages": len(head), "summary_chars": len(text),
                 "summary_budget": budget, "ratio": round(ratio, 3),
                 "after_ratio": round(after / max(1, self.window), 3),
                 "hygiene": hygiene}
        self.last_reason = "summarized"
        self.events.append(event)
        return merged, event

    # ── 观测 ────────────────────────────────────────────────
    def add_summary_usage(self, input_tokens: int, output_tokens: int) -> None:
        self.summary_input_tokens += max(0, int(input_tokens or 0))
        self.summary_output_tokens += max(0, int(output_tokens or 0))

    def stats(self) -> dict:
        return {"enabled": True, "window": self.window,
                "compressions": self.compressions, "trims": self.trims,
                "skips": self.skips, "failures": self.failures,
                "last_reason": self.last_reason,
                "cooldown_until": self._cooldown_until,
                "summary_input_tokens": self.summary_input_tokens,
                "summary_output_tokens": self.summary_output_tokens,
                "events": len(self.events)}


__all__ = [
    "ENV_ENABLED", "ENV_WINDOW", "ENV_STATE_DIR", "DEFAULT_WINDOW",
    "MAIN_THRESHOLD", "HYGIENE_THRESHOLD", "PROTECT_TAIL",
    "SUMMARY_RATIO", "SUMMARY_MIN_TOKENS", "SUMMARY_MAX_TOKENS",
    "COOLDOWN_LADDER", "MIN_WINDOW", "TRIM_PLACEHOLDER", "SUMMARY_PREFIX",
    "enabled", "window_from_env", "state_dir", "estimate_tokens",
    "message_tokens", "estimate_messages", "summary_budget",
    "is_context_overflow", "trim_tool_results", "merge_adjacent",
    "SessionCompressor",
]
