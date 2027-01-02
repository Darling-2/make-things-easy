"""子智能体式简报：控制面交给 agent 的材料先说人话。

系统里 agent 之间传递的材料（任务短名、上级交接、拆分契约、兄弟接口、
已完成子单元检索）此前多为 JSON 原样倾倒，读起来像机器日志，不像一次
清楚的交接。这里集中做纯文本渲染，规则只有三条：

1. **先说是什么**：任务/会话有清晰短名（planner 写了 ``title`` 就用它，
   否则按 purpose + 写集目录/主要文件推出「实现 alpha 模块」）。
2. **去重**：同一段目标不在简报里重复三遍；上级/总体目标相同就不重复写。
3. **有损也诚实**：字段被裁剪/超条数时写明还有多少没展开、去哪里看全文，
   不静默丢信息，也不把截断的 JSON 原样塞给读者。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

__all__ = [
    "PURPOSE_LABEL", "KIND_LABEL", "unit_label", "task_title",
    "contract_lines", "context_brief", "sibling_contracts_brief",
    "recalled_brief", "one_line", "clip_text", "action_phrase",
    "path_list", "inline_value", "field_lines",
    "foundation_index_brief", "foundation_nav_lines", "foundation_pointer",
]

PURPOSE_LABEL = {
    "build": "实现", "integrate": "整合", "verify": "验证",
    "environment": "准备环境", "deliver": "交付", "design": "设计",
    "discover": "调研", "reference": "核对资料",
}
KIND_LABEL = {
    "build": "实现（build）", "integrate": "整合（integrate）",
    "verify": "验证（verify）", "environment": "环境准备（environment）",
    "deliver": "交付（deliver）", "design": "设计（design）",
    "discover": "调研（discover）", "reference": "参考调研（reference）",
}

_GOAL_VERBS = ("修复", "重构", "实现", "编写", "补充", "补齐", "补全", "完善",
               "更新", "修改", "添加", "设计", "搭建", "调研", "调查", "梳理",
               "整理", "核对", "验证", "生成", "汇总", "整合", "交付", "迁移",
               "接入", "检查")

_NON_SUBJECT_NAMES = frozenset({
    "evidence.json", "report.md", "readme.md", "investigation.md",
    "plan.md", "notes.md", "changelog.md", "manifest.json", "summary.md",
})
_NON_SUBJECT_SUFFIXES = (".md", ".txt", ".json", ".log", ".lock", ".yaml", ".yml", ".toml")


def one_line(text) -> str:
    """把任意文本压成一行（换行/连续空白收成单空格）。"""
    return re.sub(r"\s+", " ", str(text or "")).strip()


def clip_text(text, limit: int) -> str:
    """截短并在分句/空白处收口，加「…」；不截断在半个词上。"""
    text = one_line(text)
    if limit <= 0 or len(text) <= limit:
        return text
    cut = text[:limit]
    for sep in ("。", "；", "，", ",", ";", "：", ":", " "):
        pos = cut.rfind(sep)
        if pos >= max(4, limit // 2):
            cut = cut[:pos]
            break
    return cut.rstrip("，,；;：: ") + "…"


def _scalar_text(value, *, width: int = 120) -> str:
    if isinstance(value, bool):
        return "是" if value else "否"
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    return clip_text(value, width)


def path_list(paths, *, limit: int = 16) -> str:
    """路径集合 → 反引号列表（超条数显式标「…另有 N 项」）。"""
    if isinstance(paths, str):
        paths = [paths]
    items = [one_line(x) for x in (paths or []) if one_line(x)]
    shown = "、".join(f"`{x}`" for x in items[:limit])
    if len(items) > limit:
        tail = f"…另有 {len(items) - limit} 项"
        return f"{shown} {tail}" if shown else tail
    return shown


def inline_value(value, *, width: int = 120) -> str:
    """任意 JSON 值 → 单行中文摘要（嵌套 dict/list 递归，不吐裸 JSON）。"""
    if isinstance(value, dict):
        parts = []
        for key, sub in value.items():
            text = inline_value(sub, width=width)
            if text:
                parts.append(f"{key}：{text}")
        return "；".join(parts)
    if isinstance(value, list):
        return "、".join(x for x in (
            inline_value(item, width=width) for item in value) if x)
    return _scalar_text(value, width=width)


def _nested_lines(value, *, indent: str, width: int, depth: int) -> list[str]:
    lines: list[str] = []
    if isinstance(value, dict):
        for key, sub in value.items():
            if sub in (None, "", [], {}):
                continue
            if isinstance(sub, (dict, list)) and sub and depth < 3:
                lines.append(f"{indent}- {key}：")
                lines += _nested_lines(
                    sub, indent=indent + "  ", width=width, depth=depth + 1)
            else:
                lines.append(
                    f"{indent}- {key}：{inline_value(sub, width=width)}")
        return lines
    for item in value if isinstance(value, list) else []:
        if item in (None, "", [], {}):
            continue
        lines.append(f"{indent}- {inline_value(item, width=width)}")
    return lines


def field_lines(label, value, *, prefix: str = "- ", indent: str = "  ",
                paths: bool = False, max_items: int = 12,
                width: int = 160) -> list[str]:
    """任务字段 → Markdown 要点行（路径反引号；嵌套结构缩进列表）。"""
    if value in (None, "", [], {}):
        return []
    if isinstance(value, (str, int, float, bool)):
        text = f"`{one_line(value)}`" if paths else _scalar_text(
            value, width=width)
        return [f"{prefix}{label}：{text}"]
    if isinstance(value, list):
        if all(not isinstance(x, (dict, list)) for x in value):
            if paths:
                return [f"{prefix}{label}：{path_list(value, limit=max_items)}"]
            items = [x for x in (_scalar_text(v, width=width) for v in value) if x]
            if not items:
                return []
            if len(items) <= max_items and sum(map(len, items)) <= width * 2:
                return [f"{prefix}{label}：" + "、".join(items)]
            out = [f"{prefix}{label}："]
            out += [f"{indent}- {x}" for x in items[:max_items]]
            if len(items) > max_items:
                out.append(f"{indent}- …另有 {len(items) - max_items} 项")
            return out
        rows = [x for x in value if x not in (None, "", [], {})]
        out = [f"{prefix}{label}："]
        for row in rows[:max_items]:
            text = (inline_value(row, width=width) if isinstance(row, (dict, list))
                    else _scalar_text(row, width=width))
            out.append(f"{indent}- {text}")
        if len(rows) > max_items:
            out.append(f"{indent}- …另有 {len(rows) - max_items} 项")
        return out
    if isinstance(value, dict):
        return [f"{prefix}{label}："] + _nested_lines(
            value, indent=indent, width=width, depth=0)
    return [f"{prefix}{label}：{inline_value(value, width=width)}"]


def _loads(raw):
    if isinstance(raw, (dict, list)):
        return raw
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:  # noqa: swallow（坏 JSON 返回 None：调用方走原样兜底）
        return None


def unit_label(unit_id, spec_name="", *, is_root: bool = False) -> str:
    """单元在界面/简报里的称呼：根单元 / spec.name / 「单元 <短 id>」。"""
    if is_root:
        return "根单元"
    name = str(spec_name or "").strip()
    if name:
        return name
    short = str(unit_id or "").strip()[:8]
    return f"单元 {short}" if short else "单元"




_GENERIC_TOPS = frozenset({
    "src", "lib", "libs", "app", "apps", "pkg", "packages",
    "scripts", "tests", "test", "docs",
})


def _common_top_dir(paths) -> str:
    """写集若都落在同一个模块目录下（alpha/a.py, alpha/b.py）返回该目录名。"""
    tops: set[str] = set()
    seen = False
    for raw in paths or []:
        p = str(raw or "").strip().replace("\\", "/").strip("/")
        if not p:
            continue
        seen = True
        parts = [x for x in p.split("/") if x]
        while len(parts) > 1 and parts[0].lower() in _GENERIC_TOPS:
            parts = parts[1:]
        if len(parts) < 2:
            return ""
        tops.add(parts[0])
    return next(iter(tops)) if seen and len(tops) == 1 else ""


def _subject_file(write_set) -> str:
    """写集里第一个像「要写的源码」的文件（跳过测试/证据/文档）。"""
    candidates: list[str] = []
    for raw in write_set or []:
        p = str(raw or "").strip().replace("\\", "/").strip("/")
        if not p:
            continue
        name = p.rsplit("/", 1)[-1]
        low = name.lower()
        if low in _NON_SUBJECT_NAMES:
            continue
        if low.startswith("test_") or "_test." in low or low.startswith("verify_"):
            continue
        candidates.append(name)
        if not low.endswith(_NON_SUBJECT_SUFFIXES):
            return name
    return candidates[0] if candidates else ""


def action_phrase(goal, *, limit: int = 24) -> str:
    """从目标里取一个「动宾短语」当任务名：跳过先读/等待/前置条件类分句。"""
    text = str(goal or "").replace("`", "").replace("**", "").replace("__", "")
    text = re.sub(r"(?m)^[#>\s]+", "", text).strip()
    if not text:
        return ""
    for chunk in re.split(r"[。；;\n]+", text):
        for seg in re.split(r"[，,：:]+", chunk):
            seg = seg.strip()
            if not seg:
                continue
            seg = re.sub(r"^(等待|等)[^，。]{0,48}?后[，,]?", "", seg).strip()
            seg = re.sub(
                r"^在[^，。]{0,28}?(目录|工作区|仓库|工程|项目|根目录)(内|里|中)?",
                "", seg).strip()
            seg = re.sub(r"^[（(][^）)]*[）)]\s*", "", seg).strip()
            if not seg:
                continue
            hits = [seg.index(v) for v in _GOAL_VERBS if v in seg]
            if not hits:
                continue
            seg = seg[min(hits):]
            seg = re.sub(r"^(完成(?!的)|进行)", "", seg).strip()
            if not seg:
                continue
            if "、" in seg:
                head = seg.split("、", 1)[0].strip(" ，,：:")
                if len(head) >= 4:
                    seg = head
            return clip_text(seg, limit)
    return ""


_SOURCE_SUFFIXES = (".py", ".js", ".ts", ".tsx", ".go", ".rs", ".java",
                    ".c", ".cc", ".cpp", ".h", ".sh")


def _goal_subject_file(goal) -> str:
    """目标里提到的第一个源码文件（跳过测试与文档），给调研任务当对象。"""
    for m in re.finditer(r"[\w./-]+", str(goal or "")):
        token = m.group(0).strip("./")
        name = token.rsplit("/", 1)[-1].lower()
        if not name.endswith(_SOURCE_SUFFIXES):
            continue
        if name.startswith("test_") or "_test." in name or name.startswith("verify_"):
            continue
        if token.lower().startswith("docs/"):
            continue
        return token.rsplit("/", 1)[-1]
    return ""


def _goal_verb(goal) -> str:
    text = str(goal or "")
    best = ""
    best_pos = len(text) + 1
    for verb in _GOAL_VERBS:
        pos = text.find(verb)
        if 0 <= pos < best_pos:
            best, best_pos = verb, pos
    return best


def _module_title(top: str, purpose: str) -> str:
    if not top or purpose not in {
            "build", "verify", "design", "environment", "discover", "reference"}:
        return ""
    return {
        "build": f"实现 {top} 模块",
        "verify": f"验证 {top} 模块",
        "design": f"设计 {top} 方案",
        "environment": f"准备 {top} 环境",
        "discover": f"调研 {top} 模块",
        "reference": f"调研 {top} 模块",
    }[purpose]


def _subject_title(subject: str, purpose: str, goal: str, verb: str) -> str:
    if subject and purpose != "discover":
        action = _goal_verb(goal) or verb or "实现"
        if action in {"检查", "调查", "调研"}:
            action = "实现"
        return clip_text(f"{action} {subject}", 28)
    if purpose == "discover" and subject:
        return clip_text(f"调研 {subject}", 28)
    if purpose in {"discover", "reference"}:
        mentioned = _goal_subject_file(goal)
        if mentioned:
            return clip_text(f"调研 {mentioned}", 28)
    return ""


def _explicit_title(task: dict) -> str:
    return clip_text(task.get("title") or task.get("short_name") or "", 32)


def _fallback_title(purpose: str, kind: str, verb: str, goal: str) -> str:
    fixed = {"verify": "验证核对", "environment": "准备环境",
             "design": "方案设计"}.get(purpose)
    if fixed:
        return fixed
    phrase = action_phrase(goal)
    if phrase:
        return phrase
    if purpose in {"verify", "environment", "design", "discover", "reference"}:
        return PURPOSE_LABEL[purpose]
    if kind == "explorer":
        return "调研"
    return verb or ""


def task_title(task: dict, *, role: str = "") -> str:
    """任务的清晰短名（会话卡片、任务书标题、子任务简报共用）。

    1. planner 给了 ``title`` 就用它（新计划推荐填）。
    2. 写集集中在单个模块目录 →「实现 alpha 模块」这类动宾短语。
    3. 写集里有明确源文件 →「修复 legacy_inventory.py」。
    4. 按 purpose 给独立动作名（整合核对/验证/交付…）。
    5. 从目标里提动宾短语；都不行返回空串，由调用方兜底。
    """
    if not isinstance(task, dict):
        return ""
    explicit = _explicit_title(task)
    if explicit:
        return explicit
    goal = str(task.get("goal") or "")
    purpose = str(task.get("purpose") or "").strip().lower()
    kind = str(task.get("kind") or "executor").strip().lower()
    write_set = [p for p in (task.get("write_set") or []) if isinstance(p, str)]
    verb = PURPOSE_LABEL.get(purpose) or ("调研" if kind == "explorer" else "")
    title = _module_title(_common_top_dir(write_set), purpose)
    if title:
        return title
    closed = {"integrate": "整合核对", "deliver": "交付收尾"}.get(purpose)
    if closed:
        return closed
    title = _subject_title(_subject_file(write_set), purpose, goal, verb)
    if title:
        return title
    return _fallback_title(purpose, kind, verb, goal)




def _contract_items(contract: dict) -> list[tuple[str, str]]:
    kind = str(contract.get("kind") or "").strip()
    out: list[tuple[str, str]] = []
    if kind:
        out.append(("类型", KIND_LABEL.get(kind, kind)))
    for key, label in (("deliverable", "交付物"), ("acceptance", "验收标准"),
                       ("interface", "输入输出边界"), ("independence", "独立性")):
        val = one_line(contract.get(key))
        if val:
            out.append((label, val))
    return out


def contract_lines(contract_json, *, prefix: str = "- ") -> list[str]:
    """父树契约（拆分契约）→ 人话要点行；空/无效返回空列表。"""
    contract = _loads(contract_json)
    if not isinstance(contract, dict) or not contract:
        return []
    return [f"{prefix}{label}：{val}" for label, val in _contract_items(contract)]


def _summary_bullets(summary: str, *, limit: int = 4, width: int = 180) -> list[str]:
    """把上级报告摘要（markdown 片段）取成几条结论要点。"""
    text = str(summary or "").strip()
    if not text:
        return []
    picked: list[str] = []
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#"):
            section = line.lstrip("#").strip()
            continue
        if line.startswith("```"):
            continue
        if section and section not in ("结论", "摘要", "总结", "限制", "风险"):
            continue
        if section == "限制" and picked:
            continue
        picked.append(clip_text(re.sub(r"^[-*•]\s*", "", line), width))
        if len(picked) >= limit:
            break
    if not picked:
        picked = [clip_text(text, width)]
    return [f"  - 上级结论：{x}" for x in picked]


def _handoff_field_lines(handoff: dict) -> list[str]:
    """handoff 四个语义字段的清单行（每字段最多 4 条，超出给省略行）。"""
    out: list[str] = []
    for field, label in (("decisions", "已定决策"), ("risks", "风险"),
                         ("open_questions", "未决问题"), ("assumptions", "假设")):
        items = [one_line(x) for x in (handoff.get(field) or []) if one_line(x)]
        if not items:
            continue
        out.append(f"  - {label}：")
        out += [f"    - {clip_text(x, 160)}" for x in items[:4]]
        if len(items) > 4:
            out.append(f"    - …另有 {len(items) - 4} 条（见上级 handoff.json）")
    return out


def _parent_file_list(brief: dict, handoff: dict) -> list[str]:
    """brief.files 与 handoff.deliverables 里带 path 的文件名（去重保序）。"""
    files: list[str] = []
    for row in brief.get("files") or []:
        if isinstance(row, dict) and row.get("path"):
            files.append(f"{row['path']}（{row.get('bytes', 0)} 字节）")
    for row in handoff.get("deliverables") or []:
        if isinstance(row, dict) and row.get("path"):
            files.append(str(row["path"]))
    return files


def _parent_brief_lines(raw) -> list[str]:
    brief = _loads(raw)
    if not isinstance(brief, dict):
        text = one_line(raw)
        return [f"- 上级交接（parent_brief）：{clip_text(text, 400)}"] if text else []
    out: list[str] = ["- 上级交接（parent_brief）："]
    out += _summary_bullets(str(brief.get("summary") or ""))
    handoff = brief.get("handoff") if isinstance(brief.get("handoff"), dict) else {}
    out += _handoff_field_lines(handoff)
    files = _parent_file_list(brief, handoff)
    if files:
        out.append("  - 上级已交文件：" + "、".join(dict.fromkeys(files[:8])))
    if handoff.get("complete") is False:
        why = "、".join(str(x) for x in (handoff.get("incomplete_reasons") or [])[:4])
        out.append("  - 上级交接标记为未完整" + (f"：{why}" if why else ""))
    uri = str(brief.get("report_uri") or "").strip()
    if uri:
        out.append(f"  - 上级完整报告：{uri}")
    return out if len(out) > 1 else [out[0] + "（无摘要，见上级报告）"]


def _partial_lines(raw) -> list[str]:
    data = raw if isinstance(raw, dict) else _loads(raw)
    if not isinstance(data, dict) or not data:
        text = one_line(raw)
        return [f"- 上级记下的缺口：{clip_text(text, 240)}"] if text else []
    failed = data.get("failed") or []
    out: list[str] = []
    if failed:
        out.append("- 上级记下的失败子单元（不能当作已完成，需按缺口处理）：")
        for row in failed[:6]:
            if not isinstance(row, dict):
                continue
            uid = str(row.get("unit_id") or "")
            why = one_line(row.get("failure_reason") or row.get("reason") or "")
            goal = clip_text(row.get("goal") or "", 80)
            disp = str(row.get("disposition") or "").strip()
            tail = "；".join(x for x in (
                clip_text(why, 80) if why else "",
                f"已处置：{disp}" if disp else "") if x)
            out.append(f"  - 「{goal or uid[:8]}」unit_id={uid}"
                       + (f"（{tail}）" if tail else ""))
        if len(failed) > 6:
            out.append(f"  - …另有 {len(failed) - 6} 个")
    note = one_line(data.get("parent_decision_required"))
    if note:
        out.append(f"  - 需要上级处置：{clip_text(note, 200)}")
    return out


def _child_results_lines(raw) -> list[str]:
    rows = raw if isinstance(raw, list) else _loads(raw)
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list) or not rows:
        return []
    out = ["- 子单元已经交上来的结果："]
    shown = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        goal = clip_text(row.get("goal") or row.get("unit_id") or "", 60)
        summary = clip_text(row.get("summary") or "", 140)
        if not goal and not summary:
            continue
        tail = f"：{summary}" if summary else ""
        out.append(f"  - 「{goal}」{tail}")
        shown += 1
        if shown >= 6:
            break
    if len(rows) > shown:
        out.append(f"  - …另有 {len(rows) - shown} 项（见 child_deliverables.json）")
    return out if shown else []


def _delegation_lines(raw) -> list[str]:
    data = raw if isinstance(raw, dict) else _loads(raw)
    if not isinstance(data, dict) or not data:
        return []
    kids = data.get("children") or []
    if not isinstance(kids, list) or not kids:
        return []
    out = ["- 上级动态委派出去的子单元："]
    for row in kids[:6]:
        if isinstance(row, dict):
            name = one_line(row.get("name") or row.get("goal") or "")
            out.append(f"  - {clip_text(name, 80)}")
    return out


_HANDLED_CONTEXT_KEYS = frozenset({
    "root_goal", "parent_goal", "child_contract", "parent_brief",
    "partial_delivery", "partial_delivery_resolved", "child_deliverables",
    "child_deliverables_ref", "delegation", "last_delegation",
    "lca_contracts", "sibling_contracts", "human_directives", "human",
    "governance_directives", "_unit_spec", "contract_version",
    "contracts_ref", "export_deps", "export_promises",
    "lca_contracts_ref", "sibling_contracts_ref", "parent_report",
})


def _context_goal_lines(data: dict, goal: str) -> list[str]:
    """总体目标 / 上级目标：与当前目标重复的省略。"""
    root = one_line(data.get("root_goal"))
    parent = one_line(data.get("parent_goal"))
    lines: list[str] = []
    if root and root != goal:
        lines.append(f"- 总体目标：{root}")
    if parent and parent != goal and parent != root:
        lines.append(f"- 上级目标：{parent}")
    return lines


def _context_contract_lines(data: dict, contract_json) -> list[str]:
    """本单元在父树里的职责：优先上下文里的 child_contract，否则任务书契约。"""
    contract = data.get("child_contract")
    if not isinstance(contract, dict) or not contract:
        contract = _loads(contract_json)
    if not isinstance(contract, dict) or not contract:
        return []
    items = contract_lines(contract, prefix="  - ")
    if not items:
        return []
    return ["- 本单元在父树里的职责：", *items]


def _json_or_text(value) -> str:
    if isinstance(value, str):
        return one_line(value)
    return clip_text(inline_value(value, width=120), 300)


def _context_directive_lines(data: dict) -> list[str]:
    """人工指令 / 治理约束：必须落实的硬要求，单列成行。"""
    lines: list[str] = []
    human = data.get("human_directives") or data.get("human")
    if human:
        lines.append(f"- 人工指令（必须落实）：{_json_or_text(human)}")
    gov = data.get("governance_directives")
    if gov:
        lines.append(f"- 治理约束：{_json_or_text(gov)}")
    return lines


def _context_branch_contract_lines(data: dict) -> list[str]:
    """跨分支/兄弟接口契约：一行一条；dict/单条也兼容，不输出空白行。"""
    lines: list[str] = []
    for key in ("lca_contracts", "sibling_contracts"):
        raw = data.get(key)
        if not raw:
            continue
        rows = (raw if isinstance(raw, list)
                else ([raw] if isinstance(raw, dict) else []))
        brief = sibling_contracts_brief(rows, limit=800)
        if not brief:
            continue
        lines.append(f"- 跨分支接口契约（{len(rows)} 条）：")
        lines.append("  " + brief.replace("\n", "\n  "))
    return lines


def _context_spec_lines(data: dict) -> list[str]:
    """本单元拆分规格（名称/写集/边界）。"""
    spec = data.get("_unit_spec")
    if not isinstance(spec, dict) or not spec:
        return []
    bits = [f"名称 {spec.get('name')}"] if spec.get("name") else []
    if spec.get("write_set"):
        bits.append("写集 " + "、".join(str(x) for x in spec["write_set"][:6]))
    if spec.get("interface"):
        bits.append("边界 " + clip_text(spec.get("interface"), 140))
    return ["- 拆分规格：" + "；".join(bits)] if bits else []


def _context_unknown_lines(data: dict) -> list[str]:
    """未知字段兜底：短值给一行，长值按 160 字截断，别整块 JSON 倾倒。"""
    lines: list[str] = []
    for key, val in data.items():
        if key in _HANDLED_CONTEXT_KEYS or key.startswith("_") \
                or val in (None, "", [], {}):
            continue
        text = val if isinstance(val, str) else inline_value(val, width=120)
        lines.append(f"- {key}：{clip_text(text, 160)}")
    return lines


def _context_ref_lines(data: dict) -> list[str]:
    """原始报告/完整材料的指针（人读摘要 → 详情去哪看）。"""
    lines: list[str] = []
    if data.get("parent_report"):
        lines.append("- 上级报告摘要：" + clip_text(str(data["parent_report"]), 240))
    for key, label in (("child_deliverables_ref", "子单元交付全文"),
                       ("contracts_ref", "契约文件")):
        if data.get(key):
            lines.append(f"- {label}：{data[key]}")
    return lines


def context_brief(context_json, *, unit_goal: str = "",
                  contract_json: str = "") -> list[str]:
    """继承上下文 → 一段人话要点（目标/职责/上级交接/缺口/指令/契约）。"""
    data = _loads(context_json)
    if data is None:
        text = one_line(context_json)
        return [f"- 继承约束：{clip_text(text, 600)}"] if text else []
    if not isinstance(data, dict) or not data:
        return []
    goal = one_line(unit_goal)
    lines: list[str] = []
    lines += _context_goal_lines(data, goal)
    lines += _context_contract_lines(data, contract_json)
    if data.get("parent_brief"):
        lines += _parent_brief_lines(data.get("parent_brief"))
    for key in ("partial_delivery", "partial_delivery_resolved"):
        if data.get(key):
            lines += _partial_lines(data.get(key))
    if data.get("child_deliverables"):
        lines += _child_results_lines(data.get("child_deliverables"))
    for key in ("delegation", "last_delegation"):
        if data.get(key):
            lines += _delegation_lines(data.get(key))
    lines += _context_directive_lines(data)
    lines += _context_branch_contract_lines(data)
    lines += _context_spec_lines(data)
    lines += _context_unknown_lines(data)
    lines += _context_ref_lines(data)
    return lines


def _contract_one_line(row: dict) -> str:
    if not any(k in row for k in ("interface_name", "provider_id",
                                   "consumer_id", "version")):
        return clip_text(inline_value(row, width=120), 140)
    kind = str(row.get("kind") or "").strip()
    iface = str(row.get("interface_name") or "").strip() or "（未命名接口）"
    ver = str(row.get("version") or "1")
    provider = str(row.get("provider_id") or "")[:8]
    consumer = str(row.get("consumer_id") or "")[:8]
    bits = [iface]
    if kind:
        bits.append(kind)
    bits.append(f"v{ver}")
    who = " → ".join(x for x in (provider, consumer) if x)
    if who:
        bits.append(who)
    return f"{bits[0]}（{'，'.join(bits[1:])}）" if len(bits) > 1 else bits[0]


def sibling_contracts_brief(contracts, *, limit: int = 1600) -> str:
    """兄弟接口契约 → 一行一条的人话列表；超预算写明还有多少条未展开。"""
    rows = [c for c in (contracts or []) if isinstance(c, dict)]
    if not rows:
        return ""
    lines: list[str] = []
    used = 0
    dropped = 0
    for idx, row in enumerate(rows):
        line = "- " + _contract_one_line(row)
        if used + len(line) + 1 > limit and lines:
            dropped = len(rows) - idx
            break
        lines.append(line)
        used += len(line) + 1
    text = "\n".join(lines)
    if dropped:
        text += (f"\n- …另有 {dropped} 条契约未展开（dropped_contracts={dropped}），"
                 "完整契约见 contracts/current.json")
    return text


def recalled_brief(items, *, limit: int = 6, width: int = 160) -> str:
    """已完成子单元工件检索 → 人话列表（URI + 摘要 + 来源），不堆 JSON。"""
    rows = [r for r in (items or []) if isinstance(r, dict)]
    if not rows:
        return ""
    lines: list[str] = []
    for row in rows[:limit]:
        kind = str(row.get("kind") or "artifact")
        uri = str(row.get("uri") or "")
        src = str(row.get("source_unit") or "")[:8]
        snippet = clip_text(row.get("snippet") or "", width)
        head = f"- [{kind}] {uri}"
        if src:
            head += f"（来源单元 {src}）"
        lines.append(head + (f"\n  - 摘要：{snippet}" if snippet else ""))
    if len(rows) > limit:
        lines.append(f"- …另有 {len(rows) - limit} 条（完整条目见节点召回记录）")
    return "\n".join(lines)


FOUNDATION_DIRNAME = ".foundation"
FOUNDATION_INDEX_NAME = "INDEX.md"
FOUNDATION_MARKER = ".foundation/INDEX.md"
FOUNDATION_NAV_LIMIT = 1200
FOUNDATION_NAV_MAX_LINES = 40
FOUNDATION_POINTER_FALLBACK = (
    "## .foundation 地基索引\n"
    "任务材料已挂 `.foundation/INDEX.md` 地图；优先用 read_file/search_code "
    "按路径查阅 `.foundation/ARCHITECTURE.md`、`.foundation/refs/` 参考实现与 "
    "`.foundation/benchmarks/` 基准，不要把 refs 源码整段内联。"
)


def _foundation_index_path(workspace) -> Path | None:
    if not workspace:
        return None
    path = Path(workspace) / FOUNDATION_DIRNAME / FOUNDATION_INDEX_NAME
    return path if path.is_file() else None


def _bounded_index_map(text: str, limit: int) -> str:
    raw_lines = str(text or "").splitlines()
    kept: list[str] = []
    used = 0
    cut = False
    for line in raw_lines:
        if len(kept) >= FOUNDATION_NAV_MAX_LINES or (
                kept and used + len(line) + 1 > limit):
            cut = True
            break
        kept.append(line)
        used += len(line) + 1
    body = "\n".join(kept).strip()
    if cut and body:
        body += f"\n…（其余条目见 `{FOUNDATION_DIRNAME}/{FOUNDATION_INDEX_NAME}`）"
    return body


def foundation_nav_lines(workspace, *,
                         limit: int = FOUNDATION_NAV_LIMIT) -> list[str]:
    """工作区有 .foundation/INDEX.md 时返回第一层常驻导航行，否则空列表。"""
    index_path = _foundation_index_path(workspace)
    if index_path is None:
        return []
    try:
        raw = index_path.read_text(encoding="utf-8", errors="replace")
    except OSError:  # noqa: swallow（INDEX 不可读时不阻断任务投递）
        return []
    index_map = _bounded_index_map(raw, limit)
    if not index_map:
        return []
    return [
        "## .foundation 地基索引（路径即上下文）",
        f"项目沉淀的地基地图（完整原文见 "
        f"`{FOUNDATION_DIRNAME}/{FOUNDATION_INDEX_NAME}`；此处只给地图，"
        "不内联 refs 参考源码正文）：",
        "",
        index_map,
        "",
        "需要时用 read_file / search_code 按路径查阅：",
        "- 架构、核心数据结构、状态流转与取舍：`.foundation/ARCHITECTURE.md`",
        "- 提纯参考实现：`.foundation/refs/`（按文件路径读，勿整目录粘贴）",
        "- 可运行基准与锁定真值：`.foundation/benchmarks/`（已锁定，勿改、勿删）",
    ]


def foundation_index_brief(workspace, *,
                           limit: int = FOUNDATION_NAV_LIMIT) -> str:
    """返回可直接挂进 TASK/提示词的地基导航块；无 INDEX 时返回空串。"""
    return "\n".join(foundation_nav_lines(workspace, limit=limit)).rstrip()


def _workspace_from_task_ref(task_ref) -> Path | None:
    path = Path(str(task_ref or ""))
    if not path.is_file():
        return None
    for parent in path.parents:
        if parent.name == "nodes":
            workspace = parent.parent / "workspace"
            if (workspace / FOUNDATION_DIRNAME / FOUNDATION_INDEX_NAME).is_file():
                return workspace
    return None


def _task_ref_text(task_ref) -> str:
    text = str(task_ref or "")
    if "\n" in text:
        return text
    try:
        if Path(text).is_file():
            return Path(text).read_text(encoding="utf-8", errors="replace")
    except OSError:  # noqa: swallow（TASK 正文读不出时按原始引用判断）
        return ""
    return text


def foundation_pointer(workspace: str = "", task_ref: str = "", *,
                       limit: int = 700) -> str:
    """指针/内联提示用的轻量地基导航：显式 workspace、节点路径推导或 TASK 标记。"""
    brief = foundation_index_brief(workspace, limit=limit)
    if brief:
        return brief
    derived = _workspace_from_task_ref(task_ref)
    if derived is not None:
        brief = foundation_index_brief(derived, limit=limit)
        if brief:
            return brief
    if FOUNDATION_MARKER in _task_ref_text(task_ref):
        return FOUNDATION_POINTER_FALLBACK
    return ""