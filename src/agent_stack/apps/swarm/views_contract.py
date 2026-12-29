"""swarm 视图：overview 契约校验与 diff（自 apps/swarm/views.py 拆出）。

行为与原模块一致；公开/私有名字仍由 apps/swarm/views.py 显式 re-export，
外部调用与测试不感知拆分。
"""
from __future__ import annotations

import json


_FACE_KEYS = ("gates", "tool_approvals", "panel", "triggers", "a2a",
              "a2a_push", "guardrails", "audit", "session",
              "dependencies", "gateway", "doctor_history",
              "handoff", "orca", "topology")
_OPTIONAL_FACES = frozenset(("doctor_history", "handoff"))
OVERVIEW_SCHEMA_VERSION = 1
_LEGACY_CORE_FACES = ("gates", "panel", "triggers", "orca",
                      "topology")



# overview 契约的顶层形状（第五十四批，第五十七批加法扩面）：
# 十五面分开钉类型（topology 未选主题为 None，其余恒 dict，
# 单面隔离降级也是 dict）；未知新键/新面允许（同版本加法
# 演进，消费方忽略不认识的键），已有键缺失/改类型是契约
# 破坏，校验当场报。_OPTIONAL_FACES 是同版本后来加的面：
# 旧 overview 缺席仍过校验，在场则查类型/meta 行。
_META_MODES = ("serial", "parallel")


def _is_number(value) -> bool:
    # bool 是 int 子类，耗时/计数不认 bool；NaN 的 >= 比较恒
    # False，顺带被非负检查挡下。
    return isinstance(value, (int, float)) \
        and not isinstance(value, bool)


def _validate_meta_scalars(meta: dict, errors: list) -> None:
    for key in ("face_count", "ok_count", "workers"):
        value = meta.get(key)
        if isinstance(value, bool) or not isinstance(value, int) \
                or value < 0:
            errors.append(f"meta.{key} 不是非负整数（{value!r}）")
    if meta.get("mode") not in _META_MODES:
        errors.append(f"meta.mode 非法（{meta.get('mode')!r}，"
                      f"应在 {_META_MODES} 内）")
    timeout = meta.get("timeout_ms")
    if timeout is not None and not (_is_number(timeout)
                                    and timeout > 0):
        errors.append(f"meta.timeout_ms 非法（{timeout!r}，"
                      "应为正数或 null）")
    for key in ("total_elapsed_ms", "wall_elapsed_ms"):
        value = meta.get(key)
        if not (_is_number(value) and value >= 0):
            errors.append(f"meta.{key} 不是非负数（{value!r}）")
    if not isinstance(meta.get("parallel_config_error"), str):
        errors.append("meta.parallel_config_error 缺失或不是 str")


def _validate_meta_face(key: str, face: dict, errors: list) -> None:
    elapsed = face.get("elapsed_ms")
    if not (_is_number(elapsed) and elapsed >= 0):
        errors.append(f"meta.faces.{key}.elapsed_ms "
                      f"不是非负数（{elapsed!r}）")
    for flag in ("ok", "skipped", "timed_out"):
        if not isinstance(face.get(flag), bool):
            errors.append(f"meta.faces.{key}.{flag} 不是 bool")
    if not isinstance(face.get("error"), str):
        errors.append(f"meta.faces.{key}.error 不是 str")


def _validate_meta_faces(meta: dict, errors: list) -> dict:
    faces = meta.get("faces")
    if not isinstance(faces, dict):
        errors.append("meta.faces 缺失或不是 dict")
        faces = {}
    for key in _FACE_KEYS:
        face = faces.get(key)
        if not isinstance(face, dict):
            if key not in _OPTIONAL_FACES or key in faces:
                errors.append(f"meta.faces.{key} 缺失或不是 dict")
            continue
        _validate_meta_face(key, face, errors)
    return faces


def _validate_meta_lists(meta: dict, faces: dict, errors: list) -> None:
    for key in ("failed_faces", "timed_out_faces"):
        names = meta.get(key)
        if not isinstance(names, list) or any(
                not isinstance(n, str) for n in names):
            errors.append(f"meta.{key} 缺失或不是 str list")
        elif any(n not in faces for n in names):
            errors.append(f"meta.{key} 含 meta.faces 没有的面"
                          f"（{names!r}）")
    slowest = meta.get("slowest_face")
    if slowest is not None and slowest not in faces:
        errors.append(f"meta.slowest_face 不是已知面"
                      f"（{slowest!r}）")


def _validate_meta_counts(meta: dict, faces: dict, errors: list) -> None:
    # 计数自洽（生产方不变量，同版本加面仍成立）：截断/篡改
    # 的 meta 在这里现形，不让消费方拿错计数当真。
    face_count = meta.get("face_count")
    if isinstance(face_count, int) \
            and not isinstance(face_count, bool) \
            and isinstance(faces, dict) and faces \
            and face_count != len(faces):
        errors.append(f"meta.face_count={face_count} 与 "
                      f"meta.faces 面数 {len(faces)} 不一致")
    ok_count = meta.get("ok_count")
    failed = meta.get("failed_faces")
    if isinstance(ok_count, int) and not isinstance(ok_count, bool) \
            and isinstance(face_count, int) \
            and isinstance(failed, list) \
            and ok_count != face_count - len(failed):
        errors.append(f"meta.ok_count={ok_count} 与 face_count"
                      f"-len(failed_faces) 不一致")


def _validate_meta(meta, errors: list) -> None:
    """meta 自述形状：计数/模式/逐面耗时，坏一处报一处。"""
    if not isinstance(meta, dict):
        errors.append("meta 缺失或不是 dict")
        return
    _validate_meta_scalars(meta, errors)
    faces = _validate_meta_faces(meta, errors)
    _validate_meta_lists(meta, faces, errors)
    _validate_meta_counts(meta, faces, errors)

def _validate_schema_version(version, allow_legacy: bool,
                             errors: list) -> bool:
    """校验 schema_version；返回是否为允许的 legacy 无版本形状。"""
    legacy = version is None and allow_legacy
    if version is None:
        if not allow_legacy:
            errors.append(
                "缺 schema_version（版本化前遗留形状，"
                "不能假装当前契约；尽力读核心面用 allow_legacy）")
    elif isinstance(version, bool) or not isinstance(version, int):
        errors.append(f"schema_version 不是整数（{version!r}）")
    elif version < 1:
        errors.append(f"schema_version 非法（{version}）")
    elif version > OVERVIEW_SCHEMA_VERSION:
        errors.append(
            f"schema_version={version} 高于本模块支持的 "
            f"{OVERVIEW_SCHEMA_VERSION}，先升级消费方再读")
    return legacy


def _validate_overview_faces(ov: dict, required: tuple,
                             errors: list) -> None:
    """逐面检查缺失与形状；topology 允许 null，其余须为 dict。"""
    for key in _FACE_KEYS:
        if key not in ov:
            if key in required:
                errors.append(f"{key} 面缺失")
            continue
        value = ov[key]
        if key == "topology":
            if value is not None and not isinstance(value, dict):
                errors.append("topology 面不是 dict 或 null")
        elif not isinstance(value, dict):
            errors.append(f"{key} 面不是 dict")


def validate_overview(ov, *, allow_legacy: bool = False) -> list:
    """校验 overview 是否符合当前 JSON 契约，返回错误清单（空=过）。

    allow_legacy=True 时无 schema_version 的版本化前遗留形状
    不因缺版本报错，且只要求核心面齐（新面/meta 有则查形状、
    无则不冒充）；默认严格，缺版本/缺面即报错。高于支持
    版本的 overview 明确报错不硬读——新契约可能已改语义，
    消费方须先升级。JSON 不可序列化同样是契约破坏
    （/api/console/swarm 发不出去），一并报。
    """
    errors: list[str] = []
    if not isinstance(ov, dict):
        return [f"overview 不是 dict（{type(ov).__name__}）"]
    legacy = _validate_schema_version(
        ov.get("schema_version"), allow_legacy, errors)
    required = _LEGACY_CORE_FACES if legacy else tuple(
        k for k in _FACE_KEYS if k not in _OPTIONAL_FACES)
    _validate_overview_faces(ov, required, errors)
    if "meta" in ov or not legacy:
        _validate_meta(ov.get("meta"), errors)
    try:
        json.dumps(ov, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        errors.append(f"JSON 不可序列化：{exc}")
    return errors


def overview_schema_compatibility(ov) -> dict:
    """消费方判 overview 契约状态：current/legacy/newer/invalid。

    只判版本面不查全形状（全查用 validate_overview）；legacy
    是无 schema_version 但带核心面的版本化前遗留形状，只能
    尽力读、不能假装当前契约。
    """
    base = {"supported_schema_version": OVERVIEW_SCHEMA_VERSION}
    if not isinstance(ov, dict):
        return {**base, "status": "invalid", "schema_version": None,
                "note": "overview 不是 dict"}
    version = ov.get("schema_version")
    if version is None:
        if all(k in ov for k in _LEGACY_CORE_FACES):
            return {**base, "status": "legacy_unversioned",
                    "schema_version": None,
                    "note": "版本化前遗留形状，只能尽力读核心面，"
                            "新面/meta 可能缺席"}
        return {**base, "status": "invalid", "schema_version": None,
                "note": "缺 schema_version 且核心面不全"}
    if isinstance(version, bool) or not isinstance(version, int) \
            or version < 1:
        return {**base, "status": "invalid",
                "schema_version": version,
                "note": "schema_version 不是正整数"}
    if version > OVERVIEW_SCHEMA_VERSION:
        return {**base, "status": "newer",
                "schema_version": version,
                "note": "高于本模块支持版本，先升级消费方再读，"
                        "不硬读新契约"}
    return {**base, "status": "current", "schema_version": version,
            "note": "当前契约；同版本只做加法，未知键忽略"}


# overview diff（第五十六批，口径同 swarm_doctor snapshot diff
# 第五十四批）：diff 自身形状带版本，同版本只做加法。深 diff/
# 脱敏/封顶复用 swarm_doctor 的 diff 助手（单一事实源，脱敏
# 口径不许两处漂移），本模块只定 overview 的面清单、耗时噪声
# 排除与失败面 verdict。
OVERVIEW_DIFF_SCHEMA_VERSION = 1
_DIFF_FACE_LABELS = {
    "gates": "decision gate", "tool_approvals": "工具审批",
    "panel": "checker 面板", "triggers": "触发源",
    "a2a": "A2A 委派", "a2a_push": "A2A push",
    "guardrails": "guardrail 预筛", "audit": "审计账本",
    "session": "session 历史", "dependencies": "依赖/版本",
    "gateway": "gateway/magpie",
    "doctor_history": "doctor 历史",
    "handoff": "handoff/通信账本", "orca": "Orca",
    "topology": "unit 拓扑", "meta": "投影自述",
}
# meta 耗时噪声键：单次投影墙钟实测，进 diff 只会每次全红；
# slowest_face 随抖动漂移同样排除（mode/workers/timeout/
# ok/skipped/timed_out/error 是状态，照报）。
_META_VOLATILE_KEYS = ("total_elapsed_ms", "wall_elapsed_ms",
                       "slowest_face", "source")


def _strip_volatile(value):
    """深拷贝并剔除墙钟派生键（wait_seconds 每秒自增）。

    elapsed_ms 由 doctor diff 的 volatile 集在 walk 时排除，
    这里只剔它不认的 wait_seconds；不改原 overview。
    """
    if isinstance(value, dict):
        return {k: _strip_volatile(v) for k, v in value.items()
                if k != "wait_seconds"}
    if isinstance(value, list):
        return [_strip_volatile(v) for v in value]
    return value


def _strip_meta_volatile(meta):
    if not isinstance(meta, dict):
        return meta
    out = {k: v for k, v in meta.items()
           if k not in _META_VOLATILE_KEYS}
    faces = out.get("faces")
    if isinstance(faces, dict):
        out["faces"] = {
            k: ({kk: vv for kk, vv in face.items()
                 if kk != "elapsed_ms"}
                if isinstance(face, dict) else face)
            for k, face in faces.items()}
    return out


def _failed_faces(ov) -> list | None:
    """meta.failed_faces 真数；meta 缺席/坏形状写 None 不冒充无失败。"""
    if not isinstance(ov, dict) \
            or not isinstance(ov.get("meta"), dict):
        return None
    failed = ov["meta"].get("failed_faces")
    if not isinstance(failed, list) or any(
            not isinstance(n, str) for n in failed):
        return None
    return list(failed)


def _overview_diff_side(ov) -> tuple[dict, list]:
    """一侧可比性：current 严查契约，legacy 尽力，余者不可比。"""
    compat = overview_schema_compatibility(ov)
    side = {"schema_version": compat["schema_version"],
            "compatibility": compat["status"],
            "failed_faces": _failed_faces(ov)}
    if compat["status"] == "current":
        return side, validate_overview(ov)
    if compat["status"] == "legacy_unversioned":
        return side, []
    return side, [f"{compat['status']}：{compat['note']}"]


def _diff_failed_faces(failed_b, failed_a) -> dict:
    if failed_b is None or failed_a is None:
        return {"before": failed_b, "after": failed_a,
                "added": None, "resolved": None,
                "persisting": None}
    return {
        "before": failed_b, "after": failed_a,
        "added": [f for f in _FACE_KEYS
                  if f in failed_a and f not in failed_b],
        "resolved": [f for f in _FACE_KEYS
                     if f in failed_b and f not in failed_a],
        "persisting": [f for f in _FACE_KEYS
                       if f in failed_b and f in failed_a]}


def _diff_face_result(face: str, before: dict, after: dict,
                      state: dict) -> dict:
    from agent_stack.apps.swarm.doctor import _diff_entry, _diff_value, _diff_walk
    entries: list = []
    omitted_before = state["omitted"]
    if face not in before and face not in after:
        return {"label": _DIFF_FACE_LABELS[face],
                "changed": False, "entries": [],
                "omitted": 0, "absent_both": True}
    strip = _strip_meta_volatile if face == "meta" else _strip_volatile
    if face not in before or face not in after:
        kind = "added" if face in after else "removed"
        present = strip(after.get(face) if face in after
                        else before.get(face))
        _diff_entry(entries, state, face, kind,
                    None if kind == "added"
                    else _diff_value(face, present),
                    _diff_value(face, present)
                    if kind == "added" else None)
    else:
        _diff_walk(face, face, strip(before[face]),
                   strip(after[face]), entries, state)
    return {"label": _DIFF_FACE_LABELS[face],
            "changed": bool(entries) or state["omitted"] > omitted_before,
            "entries": entries,
            "omitted": state["omitted"] - omitted_before}


def _diff_verdict(failed: dict, faces_changed: list[str]) -> str:
    if failed["added"]:
        return "worsened"
    if failed["resolved"]:
        return "improved"
    if faces_changed:
        return "changed"
    return "unchanged"


def diff_overviews(before, after) -> dict:
    """对比两份 overview，返回脱敏变化摘要（只读纯函数）。

    comparable=False 时 errors 明说原因、faces 不硬比（空面
    不冒充无变化）。verdict：worsened（新增失败面）/ improved
    （失败面消失且无新增）/ changed（面或 meta 有变化）/
    unchanged / incomparable；任一侧失败面未知（legacy 无
    meta）时 verdict 不靠失败面升降档，只判 changed/unchanged
    并在 notes 明说。未知新键/新面不比（同版本加法）。
    """
    from agent_stack.apps.swarm.doctor import (
        _DIFF_ENTRY_CAP, _diff_entry, _diff_value, _diff_walk)
    side_b, errors_b = _overview_diff_side(before)
    side_a, errors_a = _overview_diff_side(after)
    errors = [f"before {e}" for e in errors_b] \
        + [f"after {e}" for e in errors_a]
    notes = ["耗时噪声不进 diff：meta elapsed/total/wall/"
             "slowest 与各面 wait_seconds 是墙钟实测/派生；"
             "mode/workers/timeout/ok/skipped/timed_out/"
             "error 变化照报",
             "自由文本已脱敏（密钥打码、路径只留末段、敏感键"
             "整值脱敏），容器只报形状；未知新键/新面不比"]
    for tag, side in (("before", side_b), ("after", side_a)):
        if side["compatibility"] == "legacy_unversioned":
            notes.append(f"{tag} 是未版本化遗留形状：尽力比核心"
                         "面，缺席面按新增报")
        if side["failed_faces"] is None and not errors:
            notes.append(f"{tag} 失败面未知（meta 缺席/坏形状），"
                         "verdict 不靠失败面升降档")
    base = {"diff_schema_version": OVERVIEW_DIFF_SCHEMA_VERSION,
            "before": side_b, "after": side_a,
            "comparable": not errors, "errors": errors,
            "notes": notes}
    if errors:
        return {**base, "failed_faces": None, "faces": {},
                "summary": {"verdict": "incomparable",
                            "faces_changed": [],
                            "entries_total": 0,
                            "omitted_total": 0}}
    failed_b, failed_a = side_b["failed_faces"], side_a["failed_faces"]
    failed = _diff_failed_faces(failed_b, failed_a)
    faces: dict[str, dict] = {}
    state = {"omitted": 0}
    entries_total = 0
    for face in (*_FACE_KEYS, "meta"):
        block = _diff_face_result(face, before, after, state)
        entries_total += len(block["entries"])
        faces[face] = block
    faces_changed = [f for f in (*_FACE_KEYS, "meta")
                     if faces[f]["changed"]]
    verdict = _diff_verdict(failed, faces_changed)
    return {**base, "failed_faces": failed, "faces": faces,
            "summary": {"verdict": verdict,
                        "faces_changed": faces_changed,
                        "entries_total": entries_total,
                        "omitted_total": state["omitted"],
                        "entry_cap": _DIFF_ENTRY_CAP}}


def render_overview_diff_text(diff: dict) -> str:
    """diff_overviews 结果的文本形态（已脱敏，可直接贴报告）。"""
    from agent_stack.apps.swarm.doctor import _diff_fmt
    if not diff.get("comparable"):
        lines = ["swarm overview diff: 不可比"]
        lines += [f"  - {e}" for e in diff.get("errors") or []]
        return "\n".join(lines)
    failed = diff["failed_faces"]
    lines = [f"swarm overview diff: {diff['summary']['verdict']}"]
    if failed["added"] is None:
        lines.append("  失败面未知（任一侧 meta 缺席/坏形状）")
    else:
        if failed["added"]:
            lines.append("  新增失败面: "
                         + ", ".join(failed["added"]))
        if failed["resolved"]:
            lines.append("  消失失败面: "
                         + ", ".join(failed["resolved"]))
        if failed["persisting"]:
            lines.append("  持续失败面: "
                         + ", ".join(failed["persisting"]))
    for face in diff["summary"]["faces_changed"]:
        block = diff["faces"][face]
        lines.append(f"{block['label']}（{face}）:")
        for e in block["entries"]:
            if e["kind"] == "added":
                lines.append(f"  + {e['path']}: "
                             f"{_diff_fmt(e['after'])}")
            elif e["kind"] == "removed":
                lines.append(f"  - {e['path']}: "
                             f"{_diff_fmt(e['before'])}")
            else:
                lines.append(f"  ~ {e['path']}: "
                             f"{_diff_fmt(e['before'])} → "
                             f"{_diff_fmt(e['after'])}")
        if block["omitted"]:
            lines.append(f"  …另有 {block['omitted']} 条变化因"
                         "条目封顶省略")
    if diff["summary"]["verdict"] == "unchanged":
        lines.append("  无变化（耗时抖动不计）")
    return "\n".join(lines)
