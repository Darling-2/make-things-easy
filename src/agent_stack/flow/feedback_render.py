"""checker → 生产者反馈的统一渲染与申辩协议（批A）。

此前有三套渲染：`contracts.review.Verdict.feedback_text`（结构化）、
`ops/checker.feedback`、以及 Quad 主链路实际在用的最弱一套——
`quad_runner._reject` 只写 reasons[:6]+suggestions[:6]，结构化缺陷的
where/what/fix/severity/repro 全部丢弃；task 级返工把全部缺陷原样发给
每个 target，且从不分配 defect_id，于是 prompt 里教的 REBUTTAL_JSON
无从引用、引擎也不解析，申辩通道是死的。

本模块是反馈保真的单一事实源，纯函数、零 IO：

- 每条缺陷由控制面分配确定性 ``defect_id``（gate+round+序号+内容哈希），
  checker 自报的 id 不采信（防伪造/撞号）。
- actionable（有 where+fix）进必修清单；vague（缺 where 或 fix）分流为
  「待补证」，不作为 blocker 必修、不烧返工轮次（见 quad_runner._check
  与 _reject 的有界退还）。
- 缺陷按 task 归属：显式 target_task/task_id 优先，其次 where 中的路径
  与 write_set 做边界精确匹配（``a.py`` 不误命中 ``xa.py``）；无归属
  缺陷发给所有 target 并显式标注「未归属」。
- REBUTTAL_JSON 解析+结构校验：未知 defect_id / 无证据一律拒绝留痕；
  校验通过也只是「待 checker 复核」，不直接放行——验证权威在控制面。
"""
from __future__ import annotations

import hashlib
import json
import re

#: route_to 合法角色（与 ops/checker._ROUTES、flow/roles._RUNNABLE 同口径）。
VALID_ROUTES = frozenset({"explorer", "executor", "planner", "assembler"})

_SEVERITY_ORDER = {"blocker": 0, "major": 1, "minor": 2}
_DEFECT_ID_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9]*-r\d+-\d+-[0-9a-f]{8}\b")
_REBUTTAL_RE = re.compile(r"REBUTTAL_JSON\s*[:：]?\s*")


def _text(value, limit: int = 0) -> str:
    s = str(value or "").strip()
    return s[:limit] if limit and len(s) > limit else s


def _str_list(value, *, limit: int = 12, chars: int = 600) -> list[str]:
    if isinstance(value, (list, tuple)):
        items = value
    elif value:
        items = [value]
    else:
        items = []
    out = []
    for item in items:
        s = _text(item, chars)
        if s and s not in out:
            out.append(s)
        if len(out) >= limit:
            break
    return out


def defect_id(gate: str, round_no: int, index: int, defect: dict) -> str:
    """确定性缺陷 ID：同一 gate/round/内容重渲染得到同一 ID。

    内容哈希纳入 where/what/fix/severity，checker 改了缺陷内容 ID 就变，
    申辩引用旧 ID 会被判未知——这是有意的：申辩必须对着当前缺陷文本。
    """
    canonical = json.dumps(
        {k: _text(defect.get(k)) for k in
         ("where", "what", "fix", "severity", "category")},
        ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:8]
    label = re.sub(r"[^A-Za-z0-9]+", "", str(gate or "gate")) or "gate"
    return f"{label}-r{int(round_no or 0)}-{int(index) + 1}-{digest}"


def defect_content_key(defect: dict) -> str:
    """缺陷内容键：只含 where/what/fix/category，不含 gate/轮次/序号。

    defect_id 含轮次是给申辩引用用的（必须对着当前文本）；策略阶梯指纹
    若用含轮次的渲染全文，同一缺陷跨轮永远不同、阶梯永不升级。内容键
    是跨轮识别"同一缺陷"的稳定身份。
    """
    canonical = json.dumps(
        {k: _text(defect.get(k)).lower() for k in
         ("where", "what", "fix", "category")},
        ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def feedback_fingerprint(verdict: dict, defects: list[dict] | None = None) -> str:
    """返工指纹：缺陷内容键集合 + 理由（剥离 defect_id/轮次噪声）。

    同一缺陷下一轮重现（哪怕 checker 换了 severity 或 defect_id 轮次号
    变了）得到同一指纹，策略阶梯才能真正升级；缺陷集合变化则指纹变化。
    无结构化缺陷时退回理由文本指纹（objective verify 失败走这条）。
    """
    verdict = verdict if isinstance(verdict, dict) else {}
    if defects is None:
        defects = annotate_defects(verdict)
    keys = sorted(defect_content_key(d) for d in defects
                  if _text(d.get("where")) or _text(d.get("what")))
    if keys:
        return hashlib.sha256(" ".join(keys).encode()).hexdigest()[:16]
    reasons = " ".join(_str_list(verdict.get("reasons"), limit=12, chars=600))
    reasons = _DEFECT_ID_RE.sub("", reasons)
    tokens = sorted(set(re.findall(r"[a-z0-9_./-]+|[\u4e00-\u9fff]",
                                   reasons.lower())))
    return hashlib.sha256(" ".join(tokens).encode()).hexdigest()[:16]


def is_actionable(defect: dict) -> bool:
    # anchor_unverified：where 的文件路径在 checker 材料+证据里定位不到
    # （ops.checker.defect_anchors 判定），疑似编造位置——降为待补证，
    # 不进必修、不烧返工轮次，但仍渲染给生产者看。
    if defect.get("anchor_unverified"):
        return False
    return bool(_text(defect.get("where")) and _text(defect.get("fix")))


def annotate_defects(verdict: dict, *, gate: str = "",
                     round_no: int = 0) -> list[dict]:
    """把 verdict 的结构化缺陷归一化并分配 defect_id（不改原 dict）。

    issues 与 defects 是同一份表的两个名字（ops/checker 双写）；优先
    issues，缺失时退 defects；字符串缺陷归一化为 vague 结构。
    """
    verdict = verdict if isinstance(verdict, dict) else {}
    raw = verdict.get("issues")
    if not isinstance(raw, (list, tuple)) or not raw:
        raw = verdict.get("defects")
    out: list[dict] = []
    for item in raw if isinstance(raw, (list, tuple)) else []:
        if isinstance(item, dict):
            d = dict(item)
        elif _text(item):
            d = {"where": "", "what": _text(item), "fix": ""}
        else:
            continue
        severity = _text(d.get("severity")).lower()
        d["severity"] = severity if severity in _SEVERITY_ORDER else "blocker"
        d["category"] = _text(d.get("category")).lower() or "correctness"
        for key in ("where", "what", "fix"):
            d[key] = _text(d.get(key))
        d["repro"] = d.get("repro") if isinstance(d.get("repro"), dict) else {}
        d["target_task"] = _text(d.get("target_task") or d.get("task_id"))
        d["actionable"] = is_actionable(d)
        d["vague"] = not d["actionable"]
        out.append(d)
    # 必修在前：blocker/major 且 actionable 优先，vague 沉底分流。
    out.sort(key=lambda d: (0 if d["actionable"] else 1,
                            _SEVERITY_ORDER.get(d["severity"], 9)))
    for index, d in enumerate(out):
        d["defect_id"] = defect_id(gate, round_no, index, d)
    return out


def split_defects(defects: list[dict]) -> tuple[list[dict], list[dict]]:
    """(必修, 待补证/非阻断)：minor 不进必修。

    minor 口径是"只是建议，不阻塞放行"（GATE_SCHEMA），此前却进必修
    清单让 executor 为不阻塞项烧轮次。现在 minor 与 vague 同区渲染
    （顺手修、不烧轮次），必修只含 blocker/major actionable。
    """
    must = [d for d in defects if d.get("actionable")
            and d.get("severity") != "minor"]
    vague = [d for d in defects if d not in must]
    return must, vague


def _path_in_where(path: str, where: str) -> bool:
    """where 是否以路径边界精确引用 write_set 路径。

    子串匹配会让 ``a.py`` 误命中 ``xa.py`` / ``a.py.bak``，把无关 task
    一起打回。边界字符集排除路径构成字符，前后都必须是分隔符。
    目录型 write_set（以 / 结尾）按前缀匹配其下文件。
    """
    path = _text(path).replace("\\", "/")
    where = str(where or "").replace("\\", "/")
    if not path or not where:
        return False
    if path.endswith("/"):
        return bool(re.search(
            r"(?<![A-Za-z0-9_./-])" + re.escape(path), where))
    return bool(re.search(
        r"(?<![A-Za-z0-9_./-])" + re.escape(path) +
        r"(?![A-Za-z0-9_./-])", where))


def attribute_defects(defects: list[dict],
                      tasks: list[dict]) -> tuple[dict[str, list[dict]],
                                                   list[dict]]:
    """缺陷 → task 归属。返回 ({task_id: [缺陷]}, [未归属缺陷])。

    显式 target_task 指向不存在的 task 时不猜：落未归属并标注原指向，
    由渲染层显式说明，避免缺陷静默消失或错派。
    """
    by_id = {str(t.get("id")): t for t in tasks if t.get("id")}
    assigned: dict[str, list[dict]] = {tid: [] for tid in by_id}
    unassigned: list[dict] = []
    for defect in defects:
        target = _text(defect.get("target_task"))
        if target and target in by_id:
            assigned[target].append({**defect, "attribution": "explicit"})
            continue
        matched = [tid for tid, task in by_id.items()
                   if any(_path_in_where(p, defect.get("where") or "")
                          for p in task.get("write_set") or [])]
        if matched:
            for tid in matched:
                assigned[tid].append({**defect, "attribution": "write_set"})
        else:
            note = (f"target_task={target} 不在本阶段 task 清单"
                    if target else "checker 未指明归属")
            unassigned.append({**defect, "attribution": "unassigned",
                               "attribution_note": note})
    return assigned, unassigned


def _render_defect(d: dict) -> list[str]:
    head = (f"- [{d.get('defect_id')}] "
            f"[{d.get('severity')}/{d.get('category')}] "
            f"{d.get('where') or '（无位置）'}")
    if d.get("attribution") == "unassigned":
        head += f"（未归属：{d.get('attribution_note') or 'checker 未指明'}）"
    lines = [head,
             f"  问题：{d.get('what') or '（未说明）'}",
             f"  修复：{d.get('fix') or '（未给出）'}"]
    repro = d.get("repro") or {}
    if repro:
        parts = []
        if repro.get("cmd"):
            parts.append(f"cmd={_text(repro.get('cmd'), 300)}")
        if repro.get("steps"):
            parts.append("steps=" + "；".join(
                _str_list(repro.get("steps"), limit=6, chars=200)))
        if repro.get("expected"):
            parts.append(f"expected={_text(repro.get('expected'), 200)}")
        if repro.get("actual"):
            parts.append(f"actual={_text(repro.get('actual'), 200)}")
        if parts:
            lines.append("  复现：" + "；".join(parts))
    if d.get("anchor_unverified"):
        lines.append("  定位核验：where 的文件路径未出现在检查材料/证据中，"
                     "疑似编造位置，已降为待补证（不作为必修）。")
    if d.get("repro_ok") is not None:
        lines.append(f"  复现重放：{'成立' if d.get('repro_ok') else '未复现'}")
    return lines


def route_note(verdict: dict) -> tuple[str, bool, str]:
    """route_to 校验与留痕文案。返回 (route, valid, note)。

    route_to=explorer/planner 时控制面真消费：返工前先遣侦察注入
    上下文（quad_runner._run_shared_task）。非法角色判 invalid 留痕。
    """
    route = _text((verdict or {}).get("route_to")).lower()
    if not route:
        return "", True, ""
    if route not in VALID_ROUTES:
        return route, False, (
            f"检查者 route_to={route} 不是合法角色"
            f"（{'/'.join(sorted(VALID_ROUTES))}），已忽略并留痕。")
    if route in ("explorer", "planner"):
        return route, True, (
            f"检查者建议下一棒由 {route} 接手（route_to）：控制面将在"
            f"返工会话前先派 {route} 先遣侦察（只读调研/重规划），"
            "其结论注入返工上下文；原生产者仍负责交付并过同一闸门复判。")
    return route, True, (
        f"检查者建议下一棒由 {route} 接手（route_to）：该工种不走先遣"
        "侦察，仍由原生产者返工；若根因确属缺该工种，用委派/QUESTION "
        "通道提出。")


def _feedback_defect_block(lines: list, title: str, items: list) -> None:
    """一段缺陷清单标题 + 逐条渲染 + 空行收尾。"""
    lines.append(title)
    for d in items:
        lines += _render_defect(d)
    lines.append("")


def _feedback_rulings_lines(verdict: dict) -> list:
    """申辩裁决段；无裁决返回空。"""
    rulings = [r for r in (verdict.get("rebuttal_rulings") or [])
               if isinstance(r, dict)]
    if not rulings:
        return []
    lines = ["申辩裁决（checker 复核结论）："]
    for r in rulings:
        lines.append(
            f"- [{r.get('defect_id')}] {r.get('ruling')}"
            + (f"：{r.get('reason')}" if r.get("reason") else "")
            + ("（缺陷撤回，不必再改）" if r.get("ruling") == "withdrawn"
               else "（缺陷维持，按必修处理，不要重复申辩同一理由）"))
    lines.append("")
    return lines


def render_feedback(verdict: dict, *, gate: str = "", round_no: int = 0,
                    defects: list[dict] | None = None,
                    extra: str = "", dependency_note: str = "") -> str:
    """统一反馈渲染：生产者看到的审查输出，字段不静默丢弃。

    ``defects`` 传入已归属过滤的子集时只渲染子集（task 级），reasons /
    suggestions / uncertainties 仍全量带上——它们是阶段级上下文。
    """
    verdict = verdict if isinstance(verdict, dict) else {}
    if defects is None:
        defects = annotate_defects(verdict, gate=gate, round_no=round_no)
    must, vague = split_defects(defects)
    lines: list[str] = []
    if dependency_note.strip():
        lines += [dependency_note.strip(), ""]
    reasons = _str_list(verdict.get("reasons"))
    if reasons:
        lines.append("检查者结论理由：")
        lines += [f"- {r}" for r in reasons]
        lines.append("")
    if must:
        _feedback_defect_block(
            lines, "必修缺陷（逐条处理；申辩时引用 defect_id）：", must)
    if vague:
        _feedback_defect_block(
            lines,
            "待补证缺陷（checker 未给出位置或修复建议，不作为必修、"
            "不烧返工轮次；能定位就顺手修，定位不了在回复中说明缺什么证据）：",
            vague)
    suggestions = _str_list(verdict.get("suggestions"))
    if suggestions:
        lines.append("检查者建议（逐条落实后再提交）：")
        lines += [f"- {s}" for s in suggestions]
        lines.append("")
    lines += _feedback_rulings_lines(verdict)
    uncertainties = _str_list(
        verdict.get("uncertainties") or verdict.get("unresolved"))
    if uncertainties:
        lines.append("检查者未决/不确定项（不阻塞，但交付说明需回应）：")
        lines += [f"- {s}" for s in uncertainties]
        lines.append("")
    _route, _valid, note = route_note(verdict)
    if note:
        lines += [note, ""]
    if extra.strip():
        lines += [f"补充检查项（不改变本次判定）：\n{extra.strip()}", ""]
    if not lines:
        lines.append("（检查者未给出具体缺陷）")
    return "\n".join(lines).rstrip() + "\n"


def known_defect_ids(feedback_text: str, feedback_obj=None) -> set[str]:
    """从上一轮反馈（JSON 对象或渲染文本）回收合法 defect_id 集合。"""
    ids: set[str] = set()
    if isinstance(feedback_obj, dict):
        for key in ("defects", "issues"):
            for d in feedback_obj.get(key) or []:
                if isinstance(d, dict) and _text(d.get("defect_id")):
                    ids.add(_text(d.get("defect_id")))
    ids.update(_DEFECT_ID_RE.findall(str(feedback_text or "")))
    return ids


def parse_rebuttals(output: str) -> tuple[list[dict], list[dict]]:
    """容错解析 executor 输出中的 REBUTTAL_JSON。返回 (条目, 解析错误)。

    支持单个对象与对象数组；标记后允许空白/代码围栏。解析失败不抛，
    以错误条目留痕——申辩写坏了不能让 task 结果处理崩掉。
    """
    text = str(output or "")
    entries: list[dict] = []
    errors: list[dict] = []
    decoder = json.JSONDecoder()
    for match in _REBUTTAL_RE.finditer(text):
        rest = text[match.end():].lstrip()
        if rest.startswith("```"):
            rest = rest[3:].lstrip()
            if rest.lower().startswith("json"):
                rest = rest[4:].lstrip()
        if not rest.startswith(("{", "[")):
            errors.append({"raw": rest[:120], "error": "REBUTTAL_JSON 后不是 JSON"})
            continue
        try:
            value, _end = decoder.raw_decode(rest)
        except (ValueError, TypeError) as exc:
            errors.append({"raw": rest[:120],
                           "error": f"REBUTTAL_JSON 解析失败：{exc}"})
            continue
        items = value if isinstance(value, list) else [value]
        for item in items:
            if isinstance(item, dict):
                entries.append(item)
            else:
                errors.append({"raw": str(item)[:120],
                               "error": "REBUTTAL_JSON 条目不是对象"})
    return entries, errors


def validate_rebuttals(entries: list[dict], known_ids: set[str],
                       parse_errors: list[dict] | None = None) -> list[dict]:
    """申辩结构校验。校验通过 = 待 checker 复核，不等于缺陷撤回。

    拒绝情形：缺 defect_id、未知 defect_id（伪造/过期）、claim 为空、
    evidence 为空。全部留痕，调用方落事件。
    """
    records: list[dict] = []
    for err in parse_errors or []:
        records.append({"defect_id": "", "status": "rejected",
                        "reason": err.get("error") or "解析失败",
                        "claim": "", "evidence": []})
    for entry in entries or []:
        defect_id_value = _text(entry.get("defect_id") or entry.get("id"))
        claim = _text(entry.get("claim"), 1000)
        evidence = _str_list(entry.get("evidence"), limit=8, chars=500)
        if not defect_id_value:
            status, reason = "rejected", "缺 defect_id"
        elif defect_id_value not in known_ids:
            status, reason = "rejected", "未知 defect_id（伪造或已过期）"
        elif not claim:
            status, reason = "rejected", "claim 为空"
        elif not evidence:
            status, reason = "rejected", "evidence 为空，申辩必须带可核证据"
        else:
            status, reason = ("pending_checker_review",
                              "结构校验通过，待 checker 复核；缺陷未撤回、"
                              "验收不因此放行")
        records.append({"defect_id": defect_id_value, "status": status,
                        "reason": reason, "claim": claim,
                        "evidence": evidence})
    return records
