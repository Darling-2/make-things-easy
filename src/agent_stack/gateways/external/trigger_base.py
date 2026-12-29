"""触发源归一化的共享类型与请求组装原语（低层）。

从 `gateways/external/triggers.py` 抽出：平台 payload 归一化模块
`trigger_normalize.py` 与配置/验签/分发主体共享同一 `TriggerError`、
`NormalizedRequest`、目标拼接与事件类型合法域，彼此不形成导入环。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from agent_stack.gateways.message.flows import trigger_subject

class TriggerError(ValueError):
    """触发配置或事件形状非法：明确拒绝，不静默跳过或猜。"""


LINEAR_EVENT_TYPES = ("issue", "comment", "project", "cycle",
                      "document")

LINEAR_DEFAULT_EVENTS = ("issue",)

GITHUB_EVENT_TYPES = ("issues", "pull_request", "push", "workflow_run",
                      "release", "discussion")

GITHUB_DEFAULT_EVENTS = ("issues", "pull_request", "push")

WORKFLOW_FAILURE_CONCLUSIONS = ("failure", "timed_out",
                                "startup_failure")

_GOAL_MAX = 2000

_REPLY_TO_MAX = 400


@dataclass(frozen=True)
class NormalizedRequest:
    """归一化后的 intake 请求：字段与 api.submit 入参一一对应。"""

    goal: str
    submitted_by: str
    note: str
    request_id: str          # 幂等键
    reply_to: str = ""
    source: str = ""         # webhook/schedule/github_issue/file_drop
    trigger_name: str = ""
    meta: dict = field(default_factory=dict)


def _text(value) -> str:
    """None/假值归一为空串后转字符串，等价于 ``str(value or "")``。"""
    return str(value or "")


def _clean(value) -> str:
    """转字符串并去首尾空白，等价于 ``str(value or "").strip()``。"""
    return str(value or "").strip()


def _as_dict(value) -> dict:
    """是 dict 原样返回，否则空 dict；等价于
    ``value if isinstance(value, dict) else {}``，不做类型校验。"""
    return value if isinstance(value, dict) else {}


def _or_dict(value) -> dict:
    """等价于 ``value or {}``：仅假值回退空 dict，真值的非 dict
    原样保留（后续 .get 仍会按原语义抛 AttributeError）。"""
    return value or {}


def _paren_suffix(value) -> str:
    """拼 ``（value）`` 后缀；空值返回空串，等价于内联条件 f-string。"""
    return f"（{value}）" if value else ""


def _by_suffix(name) -> str:
    """拼 `` by {name}`` 后缀；空名字返回空串，等价于内联条件 f-string。"""
    return f" by {name}" if name else ""


def _compose_goal(title: str, body: str, template: str = "") -> str:
    """拼目标并守 api.submit 的 2000 字上限：截断留痕不静默。"""
    title, body = str(title or "").strip(), str(body or "").strip()
    if template.strip():
        goal = template.replace("{title}", title).replace("{body}", body)
    else:
        goal = title if not body else f"{title}\n\n{body}" if title else body
    goal = goal.strip()
    if len(goal) > _GOAL_MAX:
        goal = goal[:_GOAL_MAX - 20].rstrip() + "\n…（触发正文已截断）"
    if len(goal) < 4:
        raise TriggerError("触发事件拼不出有效目标（至少 4 个字）")
    return goal


def _request(cfg: TriggerConfig, *, goal: str, event_key: str,
             note: str, reply_to: str = "", meta: dict | None = None
             ) -> NormalizedRequest:
    if not str(event_key or "").strip():
        raise TriggerError(f"触发源 {cfg.name!r} 事件缺稳定标识，无法幂等")
    return NormalizedRequest(
        goal=goal,
        submitted_by=trigger_subject(cfg.name)[:200],
        note=note[:400],
        request_id=f"trigger:{cfg.name}:{event_key}",
        reply_to=(reply_to or cfg.reply_to)[:_REPLY_TO_MAX],
        source=cfg.kind, trigger_name=cfg.name, meta=dict(meta or {}))


