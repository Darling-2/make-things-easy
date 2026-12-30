"""Summary-level structural checks for large/generated JSON tables.

The checks deliberately avoid validating every field of the 1k-row model
rank table.  They catch malformed containers, missing identifiers and
obvious numeric type drift while keeping ``config validate`` output bounded.
"""
from __future__ import annotations

import math
from typing import Any


def _is_number(value: Any) -> bool:
    return (isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value))


def _cap_errors(name: str, label: str, errors: list[str],
                 limit: int = 8) -> list[str]:
    out = [f"config/{name}: {label}：{item}" for item in errors[:limit]]
    if len(errors) > limit:
        out.append(
            f"config/{name}: {label} 另有 {len(errors) - limit} 项未展开")
    return out


def _validate_model_rank(name: str, data: dict,
                         problems: list[str]) -> None:
    entries = data.get("entries")
    if not isinstance(entries, list):
        problems.append("config/model-rank.json: entries 必须是数组")
    else:
        errors: list[str] = []
        for index, row in enumerate(entries):
            if not isinstance(row, dict) or not isinstance(
                    row.get("model"), str) or not row["model"].strip():
                errors.append(f"entries[{index}] 缺少非空 model")
                continue
            score = row.get("score")
            if score is not None and not _is_number(score):
                errors.append(f"entries[{index}].score 不是数字")
        problems.extend(_cap_errors(
            name, f"大表摘要（{len(entries)} 条）", errors))

    difficulty = data.get("difficulty")
    if difficulty is not None and not isinstance(difficulty, dict):
        problems.append(
            "config/model-rank.json: difficulty 必须是对象")


def _validate_model_rank_kind(name: str, data: dict,
                              problems: list[str]) -> None:
    for field in ("kinds", "scores"):
        value = data.get(field)
        if value is not None and not isinstance(value, dict):
            problems.append(
                f"config/model-rank-kind.json: {field} 必须是对象")

    kinds = data.get("kinds")
    if not isinstance(kinds, dict):
        return
    errors = []
    for kind, models in kinds.items():
        if not isinstance(models, list) or not all(
                isinstance(model, str) for model in models):
            errors.append(f"kinds.{kind} 必须是字符串数组")
    problems.extend(_cap_errors(name, "kind 摘要", errors))


def _validate_model_limits(name: str, data: dict,
                           problems: list[str]) -> None:
    models = data.get("models")
    if not isinstance(models, dict):
        problems.append("config/model-limits.json: models 必须是对象")
        return
    errors = []
    numeric_fields = ("rpm", "rpd", "tpm", "tpd")
    for model, limit in models.items():
        if not isinstance(limit, dict):
            errors.append(f"models[{model!r}] 必须是对象")
            continue
        for field in numeric_fields:
            value = limit.get(field)
            if value is not None and (
                    not _is_number(value) or value < 0):
                errors.append(
                    f"models[{model!r}].{field} 必须是非负数字")
    problems.extend(_cap_errors(name, "额度表摘要", errors))


def _validate_god_exemptions(name: str, data: dict,
                             problems: list[str]) -> None:
    errors = []
    for path, exemption in data.items():
        if not isinstance(path, str) or not path.strip():
            errors.append("存在空路径键")
            continue
        if not isinstance(exemption, dict):
            errors.append(f"{path}: 豁免条目必须是对象")
            continue
        max_lines = exemption.get("max_lines")
        if max_lines is not None and (
                isinstance(max_lines, bool)
                or not isinstance(max_lines, int)
                or max_lines <= 0):
            errors.append(f"{path}.max_lines 必须是正整数")
    problems.extend(_cap_errors(name, "豁免表摘要", errors))


def _validate_hermes_profile(name: str, data: dict,
                             problems: list[str]) -> None:
    if "execution_profile" not in data:
        return
    profile = data["execution_profile"]
    if not isinstance(profile, str) or not profile.strip():
        problems.append(
            "config/hermes-profiles.example.json: "
            "execution_profile 必须是非空字符串")


def _validate_triggers(name: str, data: dict,
                       problems: list[str]) -> None:
    triggers = data.get("triggers")
    if triggers is None:
        return
    if not isinstance(triggers, list):
        problems.append(f"config/{name}: triggers 必须是数组")
        return
    errors = []
    for index, trigger in enumerate(triggers):
        if not isinstance(trigger, dict):
            errors.append(f"triggers[{index}] 必须是对象")
            continue
        if not str(trigger.get("name") or "").strip():
            errors.append(f"triggers[{index}] 缺少 name")
        if not str(trigger.get("kind") or "").strip():
            errors.append(f"triggers[{index}] 缺少 kind")
    problems.extend(_cap_errors(name, "触发器摘要", errors))


def _validate_a2a_delegates(name: str, data: dict,
                           problems: list[str]) -> None:
    delegates = data.get("delegates")
    if delegates is None:
        return
    if not isinstance(delegates, list):
        problems.append(f"config/{name}: delegates 必须是数组")
        return
    errors = []
    for index, delegate in enumerate(delegates):
        if not isinstance(delegate, dict):
            errors.append(f"delegates[{index}] 必须是对象")
            continue
        if not str(delegate.get("name") or "").strip():
            errors.append(f"delegates[{index}] 缺少 name")
    problems.extend(_cap_errors(name, "委派摘要", errors))


def _validate_capabilities(name: str, data: dict,
                           problems: list[str]) -> None:
    version = data.get("version")
    if version is not None and (
            isinstance(version, bool)
            or not isinstance(version, int) or version < 1):
        problems.append(f"config/{name}: version 必须是正整数")
    bindings = data.get("bindings")
    if bindings is not None and not isinstance(bindings, dict):
        problems.append(f"config/{name}: bindings 必须是对象")


def _validate_scheduler(name: str, data: dict,
                        problems: list[str]) -> None:
    role_caps = data.get("role_caps")
    if role_caps is None:
        return
    if not isinstance(role_caps, dict):
        problems.append("config/scheduler.json: role_caps 必须是对象")
        return
    errors = []
    for role, cap in role_caps.items():
        if isinstance(cap, bool) or not isinstance(cap, int) or cap < 1:
            errors.append(f"role_caps.{role} 必须是正整数")
    problems.extend(_cap_errors(name, "角色并发摘要", errors))


def _validate_actions(name: str, data: dict,
                      problems: list[str]) -> None:
    actions = data.get("actions")
    if actions is None:
        return
    if not isinstance(actions, dict):
        problems.append("config/actions.json: actions 必须是对象")
        return
    errors = []
    for action, spec in actions.items():
        if not isinstance(spec, dict):
            errors.append(f"actions.{action} 必须是对象")
            continue
        cmd = spec.get("cmd")
        valid_list = (isinstance(cmd, list) and cmd
                      and all(isinstance(part, str) for part in cmd))
        valid_string = isinstance(cmd, str) and bool(cmd.strip())
        if cmd is not None and not (valid_list or valid_string):
            errors.append(
                f"actions.{action}.cmd 必须是非空字符串/数组")
    problems.extend(_cap_errors(name, "动作摘要", errors))


def _validate_models(name: str, data: dict,
                     problems: list[str]) -> None:
    task_types = data.get("task_types")
    if task_types is None:
        return
    if not isinstance(task_types, dict):
        problems.append("config/models.json: task_types 必须是对象")
        return
    errors = []
    for task_type, spec in task_types.items():
        if not isinstance(spec, dict):
            errors.append(f"task_types.{task_type} 必须是对象")
            continue
        chain = spec.get("chain")
        if chain is not None and not (
                isinstance(chain, list)
                and all(isinstance(model, str) and model.strip()
                        for model in chain)):
            errors.append(
                f"task_types.{task_type}.chain 必须是非空模型字符串数组")
    problems.extend(_cap_errors(name, "模型链摘要", errors))


def _validate_tool_approval(name: str, data: dict,
                            problems: list[str]) -> None:
    try:
        from agent_stack.agents.tool_approval import parse_policy
        parse_policy(data, path=f"config/{name}")
    except Exception as exc:  # noqa: BLE001  # 策略坏形状由解析器点名
        problems.append(f"config/{name}: {exc}")


_VALIDATORS = {
    "model-rank.json": _validate_model_rank,
    "model-rank-kind.json": _validate_model_rank_kind,
    "model-limits.json": _validate_model_limits,
    "god-file-exemptions.json": _validate_god_exemptions,
    "hermes-profiles.example.json": _validate_hermes_profile,
    "triggers.json": _validate_triggers,
    "triggers.example.json": _validate_triggers,
    "a2a-delegates.json": _validate_a2a_delegates,
    "a2a-delegates.example.json": _validate_a2a_delegates,
    "capabilities.json": _validate_capabilities,
    "capabilities.example.json": _validate_capabilities,
    "scheduler.json": _validate_scheduler,
    "actions.json": _validate_actions,
    "models.json": _validate_models,
    "tool-approval.json": _validate_tool_approval,
    "tool-approval.example.json": _validate_tool_approval,
}


def validate_table_summary(name: str, data: object,
                           problems: list[str]) -> None:
    """Dispatch summary-level checks for a top-level JSON config."""
    if not isinstance(data, dict):
        return
    validator = _VALIDATORS.get(name)
    if validator is not None:
        validator(name, data, problems)
