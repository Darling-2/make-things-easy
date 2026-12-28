"""session_history —— 给无状态外部驱动接上可续跑对话项存储。

外部驱动（http/api/mailbox）的续跑靠对方运行时给的 session_id
（RunRequest.resume）；对方不给、或给了但重启就丢时，下一轮就是
失忆新开。本包装层把 `store/session_items.py`（Session 四方法
协议 + 完整性校验）接在驱动外侧：

  · 开关：驱动 opts 里 `session_items: true`（或给路径字符串）
    才启用存储，默认关、关时与未接线逐字节一致；
  · 会话键：req.resume 非空用它，为空用 `topic:key:role` 槽位键，
    下一轮同槽位读回历史拼进提示词前缀；
  · resume 回放是单独的 opt-in（opts `session_replay`，默认关）：
    对方运行时通常自己持有状态，无条件回放会把历史喂两遍；只有
    调用方确认对方状态已丢/不持有时才打开。`session_replay` 可为
    true、额度字符数（int），或 {enabled, max_chars/max_tokens}；
    单独给 `session_replay`（无 session_items）也会启用存储
    （默认路径），否则回放无历史可读；
  · 回放前按额度裁剪：额度口径与 `flow/context_budget` 的子上下文
    注入预算一致（历史块本身的字符预算，不含本轮提示词）。agents
    层不能 import flow，故这里读同一组环境变量、同一公式
    min(窗口字符×0.15, soft_cap) 推导（窗口取 agents.context
    面板，与 context_budget.model_window_tokens 同源）；显式额度
    （opts / AGENT_STACK_SESSION_REPLAY_MAX_CHARS）优先。裁剪保留
    全部 system 项 + 最近的连续轮次，丢弃条数与实际字符数进
    meta 留痕，渲染文本里也明说裁掉了多少条；
  · 回放内容过 input guardrail 注入预筛，只记录进 meta 不拦截
    （与 session.py 输入预筛同口径：历史是自有存储，命中交程序
    侧结合来源裁决，启发式不是安全边界）；
  · 历史完整性校验失败（篡改/损坏）→ 本轮明确失败、不调用驱动，
    绝不把坏历史喂给模型（回放开/关都一样）；
  · 每轮成功后追加本轮增量项（原始 user prompt + 本轮 assistant/工具项；
    不重复追加驱动累计返回的整段 conversation、不把回放块嵌回历史），
    失败轮次不入历史（错误回复不是对话事实）；
  · 存储桶键：优先 `req.history_key`（session 层按槽位+化身给定，交接
    换新化身自动用新桶，不会把上一任原始历史灌进接替者）；未给时保持
    旧 `session_key` 规则（req.resume 优先，否则 slot 键）；
  · 包装时给内层驱动打 SESSION_HISTORY_MARKER 标记：自带历史
    存储的驱动（openai_agents 的 SDK Session）据此在 run 前
    拦截双开并明确失败——两边都存会重复入账/回放两遍，二选一。
"""
from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

from agent_stack.agents.drivers.base import (
    SESSION_HISTORY_MARKER, RunRequest, RunResult)
from agent_stack.core import token_count as TC
from agent_stack.runtime.paths import home as stack_home
from agent_stack.store.session_items import (
    DEFAULT_MAX_BYTES, DEFAULT_MAX_ITEMS, DEFAULT_MAX_SESSIONS,
    SessionIntegrityError, SessionItems)

_HISTORY_HEAD = "【此前对话（系统保存的历史，仅供续跑参考）】"

#: 与 flow/context_budget 同一组环境变量/常量（分层禁止 agents→flow，
#: 靠共享 env 与公式联动；改那边口径时这里同步）。
ENV_REPLAY_MAX_CHARS = "AGENT_STACK_SESSION_REPLAY_MAX_CHARS"
ENV_CHILD_MAX_CHARS = "AGENT_STACK_CHILD_CONTEXT_MAX_CHARS"
ENV_WINDOW_CHARS = "AGENT_STACK_MODEL_WINDOW_CHARS"
ENV_SOFT_CAP = "AGENT_STACK_CHILD_CONTEXT_SOFT_CAP"
WINDOW_RATIO = 0.15
DEFAULT_SOFT_CAP = 12000
#: 与 context_budget / handoff 裁剪共用 core/token_count 这一份；
#: 额度判定量文本也走 TC.measure（默认字符口径，
#: AGENT_STACK_TOKENIZER=tiktoken 时真 token×4 折算，缺包降级留痕）。
CHARS_PER_TOKEN = TC.CHARS_PER_TOKEN
_MIN_BUDGET = 256


def _default_path() -> Path:
    env = os.environ.get("AGENT_STACK_SESSION_ITEMS_DB", "").strip()
    if env:
        return Path(env)
    return stack_home() / ".agent-stack" / "session-items.db"


def session_key(req: RunRequest) -> str:
    # 显式桶键优先：session 层按“槽位+化身”给定后，不随 req.resume 在
    # 空串/本地句柄/远端原生 id 之间切换而换桶。
    explicit = str(getattr(req, "history_key", "") or "").strip()
    if explicit:
        return explicit
    if req.resume:
        return f"resume:{req.resume}"
    return f"slot:{req.topic}:{req.key}:{req.role}"


def _turn_items(conversation: list | None, *, prompt: str,
                out: str) -> list[dict]:
    """只提取本轮新增的干净对话项，供追加进存储。

    为什么不能用 `store.add_items(result.conversation)` 原样追加：
    `api_agent` 返回的 `conversation` 是从本轮 `messages` 起点累积的完整
    列表（含 system、以及拼进了回放文本的那个 user 消息）。原样整表追加
    会（a）在驱动侧累积时把历史重复写多遍；（b）把 `render_history` 的
    输出嵌进 user 正文，下一轮回放再把上一轮的回放块一起渲染——每轮
    体积递归翻倍。

    这里统一记成：`user(本轮原始 prompt)` + 本轮首个 user 之后的增量项
    （assistant / 工具结果等，不含 system——system 由每次调用的配置决定）。
    """
    body = [dict(c) for c in (conversation or [])
            if isinstance(c, dict) and c.get("role") != "system"]
    if not body:
        return [
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": out},
        ]
    tail = body[1:] if body[0].get("role") == "user" else body
    return [{"role": "user", "content": prompt}] + tail


def _line(item: dict) -> str:
    role = str(item.get("role") or "?")
    content = str(item.get("content") or "")
    return f"[{role}] {content}" if content else ""


def render_history(items: list[dict], *, trimmed: int = 0) -> str:
    lines = [_HISTORY_HEAD]
    if trimmed > 0:
        lines.append(f"（历史超额度，已裁剪最旧的 {trimmed} 条，"
                     "只保留 system 与最近轮次）")
    for item in items:
        line = _line(item)
        if line:
            lines.append(line)
    return "\n".join(lines)


def replay_budget_chars(explicit: int | None = None) -> int:
    """历史块字符额度：显式 > 回放 env > context_budget 同口径推导。"""
    if explicit is not None and int(explicit) > 0:
        return max(_MIN_BUDGET, int(explicit))
    for env in (ENV_REPLAY_MAX_CHARS, ENV_CHILD_MAX_CHARS):
        raw = os.environ.get(env, "").strip()
        if raw:
            try:
                return max(_MIN_BUDGET, int(raw))
            except ValueError:  # noqa: swallow（env 写坏回退动态推导，不砸续跑）
                pass
    raw_cap = os.environ.get(ENV_SOFT_CAP, "").strip()
    try:
        soft_cap = int(raw_cap) if raw_cap else DEFAULT_SOFT_CAP
    except ValueError:
        soft_cap = DEFAULT_SOFT_CAP
    soft_cap = max(_MIN_BUDGET, soft_cap)
    raw_window = os.environ.get(ENV_WINDOW_CHARS, "").strip()
    window_chars = 0
    if raw_window:
        try:
            window_chars = max(1024, int(raw_window))
        except ValueError:  # noqa: swallow（env 写坏回退面板窗口）
            window_chars = 0
    if not window_chars:
        try:
            from agent_stack.agents import context as CTX
            window_chars = max(
                1024, int(CTX.tracker().window or CTX.DEFAULT_WINDOW)
                * CHARS_PER_TOKEN)
        except Exception:  # noqa: BLE001  # noqa: swallow（预算推导失败回退默认窗口，与 context_budget 同口径）
            window_chars = 131072 * CHARS_PER_TOKEN
    return max(_MIN_BUDGET, min(int(window_chars * WINDOW_RATIO), soft_cap))


def _clip_content(item: dict, max_line: int) -> dict:
    """把单条渲染行压到 max_line 字符当量内（内容尾部截断加省略号）。"""
    role = str(item.get("role") or "?")
    prefix = f"[{role}] "
    content = str(item.get("content") or "")
    if TC.measure(prefix + content) <= max_line:
        return {**item, "content": content}
    clipped = TC.clip_units(prefix + content, max_line)
    # clip_units 在字符口径下与旧实现一致（全空白内容退化为空除外）；前缀被 rstrip 吃掉
    # 只发生在额度小到连前缀都放不下时，此时内容清空不留半截标记。
    content = clipped[len(prefix):] if clipped.startswith(prefix) else ""
    return {**item, "content": content}


def trim_items(items: list[dict],
               max_chars: int) -> tuple[list[dict], int]:
    """按额度裁剪历史：保留全部 system + 最近连续轮次。

    返回 (保留项, 丢弃条数)。渲染总占用（含标题行与裁剪说明行预留，
    按 core/token_count 口径量）不超 max_chars 字符当量；system 本身
    超额时截断其内容也不丢 system；最近一条单独超额时截断保留，
    不整条丢掉最新轮次。
    """
    budget = max(_MIN_BUDGET, int(max_chars))
    visible = [it for it in items if _line(it)]
    # 预留标题行 + 裁剪说明行（说明行随条数位数变化，按上限预留；
    # 真计数口径下中文说明行当量 >48 字符预留，按口径实测取大者）
    note = "（历史超额度，已裁剪最旧的 999999 条，只保留 system 与最近轮次）"
    overhead = TC.measure(_HISTORY_HEAD) + 1 + max(48, TC.measure(note) + 1)
    room = max(0, budget - overhead)
    system = [it for it in visible
              if str(it.get("role") or "").lower() == "system"]
    rest = [it for it in visible
            if str(it.get("role") or "").lower() != "system"]
    kept_system: list[dict] = []
    used = 0
    for it in system:
        line_len = TC.measure(_line(it)) + 1
        if used + line_len <= room:
            kept_system.append(it)
            used += line_len
        else:
            clipped = _clip_content(it, max(0, room - used - 1))
            if _line(clipped):
                kept_system.append(clipped)
                used += TC.measure(_line(clipped)) + 1
    kept_rest: list[dict] = []
    for it in reversed(rest):
        line_len = TC.measure(_line(it)) + 1
        if used + line_len <= room:
            kept_rest.append(it)
            used += line_len
        elif not kept_rest and room - used > 16:
            # 最新一条单独超额：截断保留，最新轮次不整条丢
            clipped = _clip_content(it, room - used - 1)
            if _line(clipped):
                kept_rest.append(clipped)
                used += TC.measure(_line(clipped)) + 1
            break
        else:
            break
    kept_rest.reverse()
    kept = kept_system + kept_rest
    return kept, len(visible) - len(kept)


def _prescreen(text: str) -> dict:
    """input guardrail 注入预筛：只记录不拦截（见模块 docstring）。"""
    try:
        from agent_stack.agents import guardrails as G
        verdict = G.run_guardrails(
            [G.prompt_injection_guardrail()],
            G.GuardrailContext(kind=G.INPUT, text=text))
        markers = sum(int(r.detail.get("markers") or 0)
                      for r in verdict.results)
        return {"tripped": bool(verdict.blocked), "markers": markers}
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（预筛是记录面，自身故障不许拖垮续跑，错误进 meta 明说）
        return {"tripped": False, "markers": 0,
                "error": f"{type(exc).__name__}: {exc}"}


class SessionHistoryDriver:
    """包装任意 Driver，附加对话项存取。name 透传内层驱动。"""

    def __init__(self, inner, path: Path | str | None = None, *,
                 max_items: int | None = DEFAULT_MAX_ITEMS,
                 max_bytes: int | None = DEFAULT_MAX_BYTES,
                 max_sessions: int | None = DEFAULT_MAX_SESSIONS,
                 replay_resume: bool = False,
                 replay_max_chars: int | None = None):
        self.inner = inner
        self.name = getattr(inner, "name", "driver")
        self.path = Path(path) if path else _default_path()
        # 上限默认与存储层一致（500 条/8 MiB/1000 session）；
        # 显式传 None 才不设限——此前默认 None 把存储层默认
        # 上限绕过，生产历史无界膨胀（第四十二批修复）。
        self.max_items = max_items
        self.max_bytes = max_bytes
        self.max_sessions = max_sessions
        self.replay_resume = bool(replay_resume)
        self.replay_max_chars = replay_max_chars
        # 给内层驱动打标记：自带历史存储的驱动（SDK Session）
        # 据此拦截双开。标记打不上（冻结/槽位对象）不砸包装本身，
        # 那类驱动也没有自带存储面需要拦截。
        try:
            setattr(inner, SESSION_HISTORY_MARKER, True)
        except Exception:  # noqa: swallow（标记失败不砸包装，见上）
            pass

    def run(self, req: RunRequest) -> RunResult:
        try:
            store = SessionItems(session_key(req), self.path,
                                 max_items=self.max_items,
                                 max_bytes=self.max_bytes,
                                 max_sessions=self.max_sessions)
        except Exception as exc:  # noqa: BLE001（存储库打不开降级直跑；篡改校验在打开后单独 fail-closed）
            result = self.inner.run(req)
            result.meta = {**result.meta,
                           "session_items": "unavailable",
                           "session_items_error": f"{type(exc).__name__}: {exc}"[:200]}
            return result
        try:
            try:
                items = store.get_items()
            except SessionIntegrityError as exc:
                return RunResult(
                    rc=1, error=f"会话历史完整性校验失败，拒绝续跑：{exc}",
                    meta={"session_items": "integrity_error"})
            effective = req
            replayed = 0
            replay_meta: dict = {}
            if items and (not req.resume or self.replay_resume):
                budget = replay_budget_chars(self.replay_max_chars)
                kept, trimmed = trim_items(items, budget)
                if kept:
                    rendered = render_history(kept, trimmed=trimmed)
                    replayed = len(kept)
                    effective = replace(
                        req, prompt=rendered + "\n\n" + req.prompt)
                    replay_meta = {
                        "session_items_trimmed": trimmed,
                        "session_items_replay_chars": len(rendered),
                        "session_items_replay_units": TC.measure(rendered),
                        "session_items_replay_budget_chars": budget,
                        "session_items_counting_mode": TC.counting_mode(),
                        "session_items_guardrail": _prescreen(rendered),
                    }
                else:
                    replay_meta = {
                        "session_items_trimmed": trimmed,
                        "session_items_replay_chars": 0,
                        "session_items_replay_units": 0,
                        "session_items_replay_budget_chars": budget,
                        "session_items_counting_mode": TC.counting_mode(),
                    }
            result = self.inner.run(effective)
            if result.ok:
                store.add_items(_turn_items(
                    result.conversation, prompt=req.prompt,
                    out=result.out))
            result.meta = {**result.meta, **replay_meta,
                           "session_items_replayed": replayed,
                           "session_items_total": store.count(),
                           "session_items_evicted_sessions":
                               list(store.last_evicted_sessions)}
            return result
        finally:
            store.close()


def _replay_opts(opts: dict) -> tuple[bool, int | None]:
    """解析 opts.session_replay → (是否回放 resume, 显式额度|None)。"""
    raw = (opts or {}).get("session_replay")
    max_chars = (opts or {}).get("session_replay_max_chars")
    budget = None
    if isinstance(max_chars, (int, float)) and int(max_chars) > 0:
        budget = int(max_chars)
    if isinstance(raw, dict):
        if isinstance(raw.get("max_chars"), (int, float)) \
                and int(raw["max_chars"]) > 0:
            budget = int(raw["max_chars"])
        elif isinstance(raw.get("max_tokens"), (int, float)) \
                and int(raw["max_tokens"]) > 0:
            budget = int(raw["max_tokens"]) * CHARS_PER_TOKEN
        return bool(raw.get("enabled", True)), budget
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return int(raw) > 0, (int(raw) if int(raw) > 0 else budget)
    if isinstance(raw, str):
        return raw.strip().lower() in ("true", "1", "yes", "on"), budget
    return bool(raw), budget


def maybe_wrap(driver, opts: dict):
    """opts.session_items 为真才包装；字符串值当 db 路径。

    opts.session_replay 为真时同样包装（回放需要存储），并打开
    resume 回放；两者都关时原样返回、行为逐字节不变。
    """
    opts = opts or {}
    flag = opts.get("session_items")
    replay, budget = _replay_opts(opts)
    if not flag and not replay:
        return driver
    path = flag if isinstance(flag, str) and flag not in ("true", "1") else None
    caps: dict = {}
    for opt, key in (("session_items_max_items", "max_items"),
                     ("session_items_max_bytes", "max_bytes"),
                     ("session_items_max_sessions", "max_sessions")):
        if opts.get(opt) is not None:
            try:
                caps[key] = int(opts[opt])
            except (TypeError, ValueError):
                raise ValueError(f"opts.{opt} 须为整数") from None
            if caps[key] <= 0:
                raise ValueError(f"opts.{opt} 须为正整数")
    return SessionHistoryDriver(driver, path, replay_resume=replay,
                                replay_max_chars=budget, **caps)


__all__ = ["SessionHistoryDriver", "maybe_wrap", "render_history",
           "replay_budget_chars", "session_key", "trim_items"]
