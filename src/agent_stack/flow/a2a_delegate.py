"""a2a_delegate —— Unit 可选委派远端 A2A agent（第十四批）。

此前 A2A 只有发现/发任务的 client 形状（gateways/external/
a2a_client.py），编排层从不把 Unit 的活派给远端。本模块补编排
接线的数据与执行面，quad_runner 只留一个最小调用点：

  1. **配置声明、开关默认关**：`config/a2a-delegates.json` 声明
     远端 card URL + skill + 匹配条件（unit_ids / goal_contains /
     spec_kinds 至少一项，防一条配置把所有 Unit 都派出去）+
     失败策略；`AGENT_STACK_A2A_DELEGATE=on` 才启用。开关关或
     配置文件不存在 → 没有任何 Unit 被委派，行为与接线前一致。
     配置坏（坏 JSON/缺 card_url/未知策略/无匹配条件）当场抛
     A2ADelegateConfigError，不静默当没配。
  2. **远端只是生产者**：结果文本回 Unit 账本后由 quad_runner
     走既有 C2/E1 checker 验证，远端自报 completed 不算证据
     （生产/判断分离不变量）；本模块不判 pass/fail。
  3. **失败明确**：fetch/send/poll 任一失败、非 completed 终态、
     completed 但无文本，一律归一化成 ok=False 的 outcome 带
     kind/why，由调用方按配置策略降级本地执行或判失败留痕；
     不伪造成功、不吞错误。
  4. 长任务有界轮询：send 返回 submitted/working 时按配置
     poll_attempts × poll_interval_s 轮询 tasks/get，超界明确
     失败（远端任务可能还在跑，why 里点名 task_id 供人工查）。
  5. **流式选项（第十七批）**：配置 ``stream: true`` 且 card 声明
     capabilities.streaming 时走 send_task_stream，增量事件计数
     （总数 + 按 kind）进委派记录；card 未声明 streaming 时回退
     同步 send + 有界轮询并在记录里留痕 stream_fallback——
     不拿同步冒充流式，也不因对面不支持流式就放弃委派。
     流式失败同样归一化 ok=False，已收事件数如实进记录。

纪律：token 只从配置点名的环境变量读（a2a_client 口径）；card
声明 oauth2 client-credentials 时走 OAuth（配置
oauth_client_id_env/oauth_client_secret_env 点名凭据环境变量，
缺省 AGENT_STACK_A2A_OAUTH_CLIENT_ID/SECRET，oauth_scope 可
覆盖 card 要求 scope；此时 token_env 只用于拉 card，不再当
静态 token 发任务）；提示词
只带 Unit goal/spec/继承上下文摘要，不带本地路径与密钥；远端
结果文本有长度上限，截断留痕。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from agent_stack.gateways.external import a2a_client as A2A

ENV_ENABLE = "AGENT_STACK_A2A_DELEGATE"
ENV_CONFIG = "AGENT_STACK_A2A_DELEGATES_CONFIG"
ON_FAILURE_POLICIES = ("fallback_local", "fail")
MAX_RESULT_CHARS = 60_000
_TERMINAL_OK = "completed"
_TERMINAL_BAD = {"failed", "canceled", "cancelled", "rejected"}
_RECOVERABLE = {"input-required", "auth-required"}
MAX_TIMEOUT_S = 600.0
MAX_TOTAL_TIMEOUT_S = 3600.0
_POLL_BACKOFF_CAP_S = 30.0
_POLLABLE = {"submitted", "working", ""}


def _state(result) -> str:
    """远端 state 归一（v1 TASK_STATE_* 与 v0.2 小写同一词表）。

    此前直接拿 result.state 与小写词表精确比较：v1 远端回
    TASK_STATE_WORKING 不进轮询、TASK_STATE_COMPLETED 被判
    未知失败——对声明 1.0.1 的 gateway 委派必挂。分类一律
    走归一值，outcome.state 保留远端原样留痕。
    """
    return A2A.canonical_state(getattr(result, "state", ""))


class A2ADelegateConfigError(ValueError):
    """委派配置形状非法。启用状态下配置坏 = 明确失败，不静默降级。"""


@dataclass
class DelegateConfig:
    name: str
    card_url: str
    skill: str = ""
    unit_ids: list[str] = field(default_factory=list)
    goal_contains: list[str] = field(default_factory=list)
    spec_kinds: list[str] = field(default_factory=list)
    on_failure: str = "fallback_local"
    timeout_s: float = A2A.DEFAULT_TIMEOUT
    token_env: str = ""
    oauth_client_id_env: str = ""
    oauth_client_secret_env: str = ""
    oauth_scope: str = ""
    poll_attempts: int = 10
    poll_interval_s: float = 2.0
    stream: bool = False
    total_timeout_s: float = 0.0  # 0=按 timeout/poll 推导（有硬上限）

    def matches(self, unit) -> bool:
        """任一声明条件命中即委派；无条件在 load 时已被拒绝。"""
        if self.unit_ids and str(unit.unit_id) in self.unit_ids:
            return True
        goal = str(getattr(unit, "goal", "") or "")
        if any(s and s in goal for s in self.goal_contains):
            return True
        kind = str((getattr(unit, "spec", None) or {}).get("kind") or "")
        return bool(kind and kind in self.spec_kinds)


@dataclass
class DelegationOutcome:
    ok: bool
    delegate: str = ""
    card_name: str = ""
    skill: str = ""
    task_id: str = ""
    context_id: str = ""
    state: str = ""
    text: str = ""
    truncated: bool = False
    error_kind: str = ""
    why: str = ""
    polls: int = 0
    stream_requested: bool = False
    stream_used: bool = False
    stream_fallback: str = ""
    stream_events: int = 0
    stream_event_kinds: dict = field(default_factory=dict)
    recoverable: bool = False
    gate_id: str = ""
    data: dict = field(default_factory=dict)
    data_parts: list[dict] = field(default_factory=list)
    file_parts: list[dict] = field(default_factory=list)

    def ledger_row(self) -> dict:
        """进 Unit 账本/记录文件的形状（全文只进 deliverable 材料）。"""
        return {
            "delegate": self.delegate, "card_name": self.card_name,
            "skill": self.skill, "task_id": self.task_id,
            "context_id": self.context_id, "state": self.state,
            "ok": self.ok, "error_kind": self.error_kind,
            "why": self.why[:400], "polls": self.polls,
            "stream_requested": self.stream_requested,
            "stream_used": self.stream_used,
            "stream_fallback": self.stream_fallback[:240],
            "stream_events": self.stream_events,
            "stream_event_kinds": dict(self.stream_event_kinds),
            "recoverable": self.recoverable, "gate_id": self.gate_id,
            "data_keys": sorted(str(k) for k in self.data)[:40],
            "data_parts": len(self.data_parts),
            "file_parts": len(self.file_parts),
            "text_chars": len(self.text), "truncated": self.truncated,
            "text_sha256": hashlib.sha256(
                self.text.encode("utf-8")).hexdigest() if self.text else "",
        }


def enabled() -> bool:
    return str(os.environ.get(ENV_ENABLE, "")).strip().lower() in (
        "1", "on", "true", "yes")


def config_path() -> Path:
    raw = str(os.environ.get(ENV_CONFIG, "")).strip()
    if raw:
        return Path(raw).expanduser()
    return (Path(__file__).resolve().parents[3]
            / "config" / "a2a-delegates.json")


def _str_list(raw, field_name: str, name: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(
            isinstance(v, str) and v.strip() for v in raw):
        raise A2ADelegateConfigError(
            f"delegate {name!r} 的 {field_name} 必须是非空字符串列表")
    return [v.strip() for v in raw]


def _stripped(raw: dict, key: str) -> str:
    """读取可选字符串字段：None/缺省按空串处理，去除首尾空白。"""
    return str(raw.get(key) or "").strip()


def _require_identity(raw, index: int) -> tuple[str, str]:
    """校验 delegate 行是对象且 name/card_url 非空，返回两者。"""
    if not isinstance(raw, dict):
        raise A2ADelegateConfigError(f"delegates[{index}] 必须是对象")
    name = _stripped(raw, "name")
    card_url = _stripped(raw, "card_url")
    if not name:
        raise A2ADelegateConfigError(f"delegates[{index}] 缺 name")
    if not card_url:
        raise A2ADelegateConfigError(f"delegate {name!r} 缺 card_url")
    return name, card_url


def _validate_stream(raw, name: str, cfg: "DelegateConfig") -> None:
    """stream 必须是布尔值，校验通过后写回 cfg。"""
    stream_raw = raw.get("stream", False)
    if not isinstance(stream_raw, bool):
        raise A2ADelegateConfigError(
            f"delegate {name!r} stream 必须是布尔值：{stream_raw!r}")
    cfg.stream = stream_raw


def _parse_timing(raw, name: str, cfg: "DelegateConfig") -> None:
    """解析并校验 timeout/poll 数值字段，再按上限钳制。"""
    try:
        cfg.timeout_s = float(raw.get("timeout_s") or A2A.DEFAULT_TIMEOUT)
        cfg.poll_attempts = int(raw.get("poll_attempts", 10))
        cfg.poll_interval_s = float(raw.get("poll_interval_s", 2.0))
        cfg.total_timeout_s = float(raw.get("total_timeout_s") or 0)
    except (TypeError, ValueError) as exc:
        raise A2ADelegateConfigError(
            f"delegate {name!r} 数值字段非法：{exc}") from exc
    if cfg.timeout_s <= 0 or cfg.poll_attempts < 0 \
            or cfg.poll_interval_s < 0 or cfg.total_timeout_s < 0:
        raise A2ADelegateConfigError(
            f"delegate {name!r} timeout/poll 数值必须非负且 timeout>0")
    cfg.timeout_s = min(cfg.timeout_s, MAX_TIMEOUT_S)
    cfg.total_timeout_s = min(cfg.total_timeout_s, MAX_TOTAL_TIMEOUT_S)
    cfg.poll_attempts = min(cfg.poll_attempts, 120)
    cfg.poll_interval_s = min(cfg.poll_interval_s, 60.0)


def _parse_one(raw, index: int) -> DelegateConfig:
    name, card_url = _require_identity(raw, index)
    cfg = DelegateConfig(
        name=name, card_url=card_url,
        skill=_stripped(raw, "skill"),
        unit_ids=_str_list(raw.get("unit_ids"), "unit_ids", name),
        goal_contains=_str_list(
            raw.get("goal_contains"), "goal_contains", name),
        spec_kinds=_str_list(raw.get("spec_kinds"), "spec_kinds", name),
        on_failure=str(raw.get("on_failure")
                       or "fallback_local").strip(),
        token_env=_stripped(raw, "token_env"),
        oauth_client_id_env=_stripped(raw, "oauth_client_id_env"),
        oauth_client_secret_env=_stripped(raw, "oauth_client_secret_env"),
        oauth_scope=_stripped(raw, "oauth_scope"))
    _validate_stream(raw, name, cfg)
    if not (cfg.unit_ids or cfg.goal_contains or cfg.spec_kinds):
        raise A2ADelegateConfigError(
            f"delegate {name!r} 无匹配条件（unit_ids/goal_contains/"
            "spec_kinds 至少一项），拒绝把所有 Unit 都派给远端")
    if cfg.on_failure not in ON_FAILURE_POLICIES:
        raise A2ADelegateConfigError(
            f"delegate {name!r} on_failure={cfg.on_failure!r} 不认识"
            f"（可选 {ON_FAILURE_POLICIES}）")
    _parse_timing(raw, name, cfg)
    return cfg


def load_delegates(path: Path | None = None) -> list[DelegateConfig]:
    """读配置；文件不存在 = 空表（行为不变），坏配置当场报错。"""
    path = path or config_path()
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise A2ADelegateConfigError(
            f"委派配置 {path} 读取/解析失败：{exc}") from exc
    rows = raw.get("delegates") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise A2ADelegateConfigError(
            f"委派配置 {path} 必须是含 delegates 列表的对象")
    out, seen = [], set()
    for i, row in enumerate(rows):
        cfg = _parse_one(row, i)
        if cfg.name in seen:
            raise A2ADelegateConfigError(f"delegate 重名：{cfg.name!r}")
        seen.add(cfg.name)
        out.append(cfg)
    return out


def delegate_for_unit(unit) -> DelegateConfig | None:
    """开关关 → None（不读配置、不联网）；开 → 首个命中的声明。"""
    if not enabled():
        return None
    for cfg in load_delegates():
        if cfg.matches(unit):
            return cfg
    return None


MAX_CONTRACT_CHARS = 4000
MAX_CONTRACT_ITEMS = 50


def _clean_scalar(value, limit: int = 2000) -> str:
    """字符串脱敏并按字符上限截断。"""
    from agent_stack.ports.obslog import redact
    return redact(str(value or "").strip())[:limit]


def _shrink_value(value, limit: int):
    """递归裁剪容器条目数与字符串长度。"""
    if isinstance(value, str):
        return value[:limit]
    if isinstance(value, list):
        return [_shrink_value(v, limit) for v in value[:MAX_CONTRACT_ITEMS]]
    if isinstance(value, dict):
        return {str(k)[:80]: _shrink_value(v, limit)
                for k, v in list(value.items())[:MAX_CONTRACT_ITEMS]}
    return value


def _json_size(value) -> int:
    """估算 JSON 序列化后的字符长度（仅用于体积控制）。"""
    try:
        return len(json.dumps(value, ensure_ascii=False, sort_keys=True,
                              default=str))
    except (TypeError, ValueError):
        return 10 ** 9


def _fitted(value, *, cap: int = MAX_CONTRACT_CHARS):
    """脱敏清洗并按 JSON 体积裁剪，仍超则退化为可读摘要。"""
    from agent_stack.ports.obslog import clean_fields
    cleaned = clean_fields(value)
    if _json_size(cleaned) <= cap:
        return cleaned
    for limit in (200, 80, 32, 12):
        shrunk = _shrink_value(cleaned, limit)
        if _json_size(shrunk) <= cap:
            return shrunk
    raw = json.dumps(cleaned, ensure_ascii=False, sort_keys=True, default=str)
    return {"truncated": True, "bytes": len(raw.encode("utf-8")),
            "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
            "keys": sorted(cleaned.keys())[:40]
            if isinstance(cleaned, dict) else []}


def build_contract_data(unit) -> dict:
    """把 Unit 契约组装成脱敏裁剪后的干净结构化 dict（DataPart 载荷）。"""
    spec = dict(getattr(unit, "spec", None) or {})
    data: dict = {
        "schema": "agent-stack.a2a.delegation.v1",
        "unit_id": _clean_scalar(getattr(unit, "unit_id", ""), 200),
        "goal": _clean_scalar(getattr(unit, "goal", ""), 2000),
    }
    for key in ("deliverable", "acceptance", "interface"):
        value = _clean_scalar(spec.get(key), 2000)
        if value:
            data[key] = value
    for key in ("write_set", "verify_commands", "rubric"):
        value = spec.get(key)
        if value:
            data[key] = _fitted(value)
    inherit = getattr(unit, "inherit_context", None)
    if isinstance(inherit, dict) and inherit:
        child_contract = inherit.get("child_contract")
        if child_contract:
            data["child_contract"] = _fitted(child_contract)
        data["inherit_context"] = _fitted(inherit)
    return data


def _scalar_text(value) -> str:
    """单值脱敏成一行文本（None/空显示占位）。"""
    from agent_stack.ports.obslog import redact
    if value is None:
        return "（无）"
    text = redact(str(value)).replace("\r", " ").replace("\n", " ").strip()
    return text[:400] if text else "（空）"


def _render_value_lines(value, *, depth: int = 0, cap: int = 40) -> list[str]:
    """结构化值渲染为缩进列表文本（不使用 JSON 倾倒）。"""
    pad = "  " * depth
    lines: list[str] = []
    if isinstance(value, dict):
        items = list(value.items())
        for idx, (key, item) in enumerate(items):
            if idx >= cap:
                lines.append(f"{pad}- …（其余 {len(items) - cap} 项省略）")
                break
            name = _scalar_text(key)[:120]
            if isinstance(item, (dict, list)) and item:
                lines.append(f"{pad}- {name}：")
                lines.extend(_render_value_lines(
                    item, depth=depth + 1, cap=cap))
            else:
                lines.append(f"{pad}- {name}：{_scalar_text(item)}")
        return lines or [f"{pad}- （空）"]
    if isinstance(value, (list, tuple)):
        items = list(value)
        for idx, item in enumerate(items):
            if idx >= cap:
                lines.append(f"{pad}- …（其余 {len(items) - cap} 项省略）")
                break
            if isinstance(item, (dict, list)) and item:
                lines.extend(_render_value_lines(
                    item, depth=depth + 1, cap=cap))
            else:
                lines.append(f"{pad}- {_scalar_text(item)}")
        return lines or [f"{pad}- （空）"]
    return [f"{pad}- {_scalar_text(value)}"]


def _section_lines(title: str, value, *, max_lines: int = 40) -> str:
    """标题 + 缩进列表小节（超行数截断留痕）。"""
    rendered = _render_value_lines(value, cap=40)
    if len(rendered) > max_lines:
        rendered = rendered[:max_lines] + [
            f"- …（共 {len(rendered)} 行，其余省略）"]
    return f"## {title}\n" + "\n".join(rendered)


def build_prompt(unit, *, role: str = "") -> str:
    """给远端的任务文本：人话目标、交付物、验收口径与命令/rubric 列表。"""
    from agent_stack.ports.obslog import clean_fields
    spec = dict(getattr(unit, "spec", None) or {})
    lines = [f"# 委派任务（{role or 'executor'}）",
             f"## 目标\n{_clean_scalar(getattr(unit, 'goal', ''), 2000)}"]
    for key, title in (("deliverable", "交付物"),
                       ("acceptance", "验收口径"),
                       ("interface", "接口契约")):
        value = _clean_scalar(spec.get(key), 2000)
        if value:
            lines.append(f"## {title}\n{value}")
    for key, title in (("write_set", "写集（软分工）"),
                       ("verify_commands", "验收命令（控制面会真实执行）"),
                       ("rubric", "证据核验清单 rubric")):
        value = spec.get(key)
        if value:
            lines.append(_section_lines(title, value))
    inherit = getattr(unit, "inherit_context", None)
    child_contract = inherit.get("child_contract") \
        if isinstance(inherit, dict) else None
    if child_contract:
        lines.append(_section_lines("父树契约 child_contract",
                                    child_contract))
    if isinstance(inherit, dict) and inherit:
        summary = _section_lines(
            "继承上下文（摘要）", clean_fields(inherit), max_lines=60)
        if len(summary) > 3000:
            summary = summary[:3000] + "\n- …（摘要已截断）"
        lines.append(summary)
    lines.append("## 回报要求\n给出完整产物文本与依据；不要只报状态。")
    return "\n\n".join(lines)


def _structured_payload(result) -> dict:
    """从远端结果收集 DataPart/FilePart 并合并成结构化交接字段。"""
    parts = [dict(p) for p in (getattr(result, "data_parts", None) or [])
             if isinstance(p, dict)]
    files = [dict(f) for f in (getattr(result, "file_parts", None) or [])
             if isinstance(f, dict)]
    merged: dict = {}
    for part in parts:
        for key, value in part.items():
            merged.setdefault(str(key), value)
    return {"data": merged, "data_parts": parts, "file_parts": files}


def _outcome_from(cfg: DelegateConfig, result: A2A.A2AResult,
                  *, polls: int, stream: dict | None = None
                  ) -> DelegationOutcome:
    text = str(result.text or "")
    truncated = len(text) > MAX_RESULT_CHARS
    if truncated:
        text = text[:MAX_RESULT_CHARS]
    base = dict(delegate=cfg.name, card_name=result.card_name,
                skill=cfg.skill, task_id=result.task_id,
                context_id=result.context_id, state=result.state,
                polls=polls, **(stream or {}),
                **_structured_payload(result))
    if _state(result) != _TERMINAL_OK:
        return DelegationOutcome(
            ok=False, error_kind="remote_state",
            why=(f"远端任务 {result.task_id or '(无 id)'} 终态 "
                 f"{result.state or '(未知)'}，不采信为完成"),
            text=text, truncated=truncated, **base)
    if not text.strip():
        return DelegationOutcome(
            ok=False, error_kind="empty_result",
            why="远端报 completed 但无文本产物，不生成空交付", **base)
    return DelegationOutcome(ok=True, text=text,
                             truncated=truncated, **base)


def _recoverable_outcome(cfg, unit, result, *, polls, stream,
                         life=None) -> DelegationOutcome:
    """input-required/auth-required → 建 gate 转 needs-human。

    不判失败终态：已产文本/task_id/context_id 全保留在 outcome，
    gate 镜像 needs-human 清单可见；人补输入/授权后凭 task_id
    续跑。建 gate 失败也如实留痕 why，不伪装已转人工。
    """
    text = str(result.text or "")[:MAX_RESULT_CHARS]
    gate_id, gate_note = "", ""
    try:
        from agent_stack.flow import decision_gate as DG
        kind = ("permission" if _state(result) == "auth-required"
                else "question")
        out = DG.create_gate(
            f"A2A 远端 {cfg.name} 任务 {result.task_id or '(无 id)'} "
            f"状态 {result.state}，需要补充"
            + ("授权" if kind == "permission" else "输入")
            + (f"：{text[:300]}" if text.strip() else ""),
            kind=kind,
            options=None if kind == "permission" else [
                {"id": "provided", "label": "已提供所需输入（见备注）"},
                {"id": "abandon", "label": "放弃远端任务，本地继续"}],
            topic=str(getattr(unit, "topic", "") or ""),
            unit_id=str(getattr(unit, "unit_id", "") or ""),
            task_id="" if getattr(unit, "unit_id", "") else (
                result.task_id or "a2a-delegate"),
            asked_by=f"a2a:{cfg.name}",
            mirror_needs_human=True,
            external={"source": "a2a_delegate", "delegate": cfg.name,
                      "a2a_task_id": result.task_id,
                      "context_id": result.context_id,
                      "state": result.state},
            dedupe_key=(f"a2a:{cfg.name}:{result.task_id}:"
                        f"{result.state}"),
            life=life)
        if out.get("ok"):
            gate_id = str((out.get("gate") or {}).get("gate_id") or "")
        else:
            gate_note = f"；建 gate 失败：{out.get('why') or '未知'}"
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（转人工失败留痕，不改可恢复定性）
        gate_note = f"；建 gate 异常：{type(exc).__name__}: {exc}"
    return DelegationOutcome(
        ok=False, delegate=cfg.name, card_name=result.card_name,
        skill=cfg.skill, task_id=result.task_id,
        context_id=result.context_id, state=result.state,
        text=text, truncated=len(str(result.text or "")) > MAX_RESULT_CHARS,
        error_kind=_state(result).replace("-", "_"), polls=polls,
        recoverable=True, gate_id=gate_id, **stream,
        **_structured_payload(result),
        why=(f"远端任务 {result.task_id or '(无 id)'} {result.state}："
             "可恢复中断，已转 needs-human"
             + (f"（gate {gate_id}）" if gate_id else "")
             + "，补齐后凭 task_id 续跑，不丢已产文本" + gate_note))


def _total_budget_s(cfg: DelegateConfig) -> float:
    if cfg.total_timeout_s > 0:
        return min(cfg.total_timeout_s, MAX_TOTAL_TIMEOUT_S)
    derived = (cfg.timeout_s * (2 + cfg.poll_attempts)
               + cfg.poll_attempts * _POLL_BACKOFF_CAP_S)
    return min(derived, 1800.0)


def _send_or_stream(card, cfg: DelegateConfig, prompt: str,
                    task_token_env: str, oauth_kw: dict, stream: dict,
                    call_timeout, data: dict | None = None
                    ) -> "A2ATaskResult":
    """优先流式发送（card 声明支持时），否则回退同步 send；更新流统计。"""
    if cfg.stream and card.supports_streaming:
        kinds: dict[str, int] = {}

        def _count(event) -> None:
            kinds[event.kind] = kinds.get(event.kind, 0) + 1

        result = A2A.send_task_stream(
            card, prompt, skill_id=cfg.skill, on_event=_count,
            data=data, timeout=call_timeout(), token_env=task_token_env,
            **oauth_kw)
        stream.update(stream_used=True,
                      stream_events=sum(kinds.values()),
                      stream_event_kinds=kinds)
        return result
    if cfg.stream:
        stream["stream_fallback"] = (
            f"card {card.name!r} 未声明 "
            "capabilities.streaming=true，回退同步 "
            "message/send + 有界轮询")
    return A2A.send_task(card, prompt,
                         skill_id=cfg.skill,
                         data=data,
                         timeout=call_timeout(),
                         token_env=task_token_env, **oauth_kw)


def _poll_until_terminal(card, result, cfg: DelegateConfig,
                         task_token_env: str, oauth_kw: dict, *,
                         remaining, call_timeout, sleep) -> tuple:
    """有界轮询直到终态/无 task_id/次数耗尽/总 deadline 到；返回 (result, polls)。"""
    polls = 0
    while _state(result) in _POLLABLE and result.task_id \
            and polls < cfg.poll_attempts:
        if remaining() <= 0:
            break
        wait = min(cfg.poll_interval_s * (2 ** polls),
                   _POLL_BACKOFF_CAP_S, max(0.0, remaining()))
        if wait:
            sleep(wait)
        if remaining() <= 0:
            break
        result = A2A.get_task(card, result.task_id,
                              timeout=call_timeout(),
                              token_env=task_token_env, **oauth_kw)
        polls += 1
    return result, polls


def _terminal_outcome(cfg: DelegateConfig, card, unit, result, *, polls: int,
                      stream: dict, life) -> DelegationOutcome:
    """按终态分类生成归一化结果：轮询耗尽/可恢复/确定终态/未知状态。"""
    if _state(result) in _POLLABLE:
        return DelegationOutcome(
            ok=False, delegate=cfg.name, card_name=card.name,
            skill=cfg.skill, task_id=result.task_id,
            context_id=result.context_id, state=result.state,
            error_kind="poll_exhausted", polls=polls, **stream,
            **_structured_payload(result),
            why=(f"远端任务 {result.task_id or '(无 id)'} 轮询 "
                 f"{polls} 次仍 {result.state or '(未知)'}，"
                 "有界放弃（远端可能仍在跑，凭 task_id 人工查）"))
    if _state(result) in _RECOVERABLE:
        return _recoverable_outcome(
            cfg, unit, result, polls=polls, stream=stream, life=life)
    if _state(result) in _TERMINAL_BAD or _state(result) == _TERMINAL_OK:
        return _outcome_from(cfg, result, polls=polls, stream=stream)
    return DelegationOutcome(
        ok=False, delegate=cfg.name, card_name=card.name,
        skill=cfg.skill, task_id=result.task_id,
        context_id=result.context_id, state=result.state,
        error_kind="remote_state", polls=polls, **stream,
        **_structured_payload(result),
        why=f"远端任务状态 {result.state!r} 不认识，不猜完成")


def run_delegation(cfg: DelegateConfig, unit, *, role: str = "",
                   sleep=time.sleep, life=None,
                   clock=time.monotonic) -> DelegationOutcome:
    """fetch card → send → 有界轮询。一切失败归一化 ok=False。

    不抛 A2AClientError（调用方按策略处置）；编程错误照常抛。
    """
    stream: dict = {"stream_requested": bool(cfg.stream),
                    "stream_used": False, "stream_fallback": "",
                    "stream_events": 0, "stream_event_kinds": {}}
    deadline = clock() + _total_budget_s(cfg)

    def remaining() -> float:
        return deadline - clock()

    def call_timeout() -> float:
        left = remaining()
        if left <= 0:
            raise A2A.A2AClientError(
                "deadline_exceeded",
                f"委派总时长上限 {_total_budget_s(cfg):g}s 已耗尽，"
                "不再发起新请求")
        return min(cfg.timeout_s, left)

    try:
        card = A2A.fetch_card(cfg.card_url, timeout=call_timeout(),
                              token_env=cfg.token_env)
        task_token_env = "" if card.declares_oauth else cfg.token_env
        oauth_kw = {
            "oauth_client_id_env": cfg.oauth_client_id_env,
            "oauth_client_secret_env": cfg.oauth_client_secret_env,
            "oauth_scope": cfg.oauth_scope}
        prompt = build_prompt(unit, role=role)
        contract = build_contract_data(unit)
        result = _send_or_stream(
            card, cfg, prompt, task_token_env, oauth_kw, stream,
            call_timeout, data=contract)
        result, polls = _poll_until_terminal(
            card, result, cfg, task_token_env, oauth_kw,
            remaining=remaining, call_timeout=call_timeout, sleep=sleep)
        return _terminal_outcome(
            cfg, card, unit, result, polls=polls, stream=stream, life=life)
    except A2A.A2AClientError as exc:
        if cfg.stream and not stream["stream_used"]:
            stream["stream_used"] = exc.events_received > 0
            stream["stream_events"] = exc.events_received
        return DelegationOutcome(
            ok=False, delegate=cfg.name, skill=cfg.skill,
            error_kind=exc.kind, why=str(exc)[:400], **stream)


__all__ = ["ENV_ENABLE", "ENV_CONFIG", "ON_FAILURE_POLICIES",
           "MAX_RESULT_CHARS", "MAX_CONTRACT_CHARS",
           "A2ADelegateConfigError", "DelegateConfig", "DelegationOutcome",
           "enabled", "config_path", "load_delegates",
           "delegate_for_unit", "build_contract_data", "build_prompt",
           "run_delegation"]
