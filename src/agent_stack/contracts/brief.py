"""任务书（Task Brief）契约：把一句模糊的高级目标变成可验收的交付合同。

为什么需要它
------------
用户只给一句高级指令时，系统此前只有 ``topic.goal`` 一句原文：
C1 规划、C4 拆分、F1 终审各自从这句原文里"猜"交付物与验收标准，
同一个目标在不同阶段可能被理解成不同的东西，最终交付质量取决于
模型当轮的即兴发挥。

任务书把"我理解你要什么"显式化、标准化：

  · 目标（objective）与任务类型（task_type）
  · 交付物清单（deliverables）：每项都带可检查的验收标准
  · 约束 / 非目标 / 默认假设 / 待澄清问题（不阻塞，写明默认答案）
  · 质量评分标准（quality_rubric）与完成定义（definition_of_done）

本模块是**纯函数**：不读文件、不调模型、不写状态（零依赖）。
确定性构建：同一目标与交付契约得到同一份任务书（created_at 由调用方
传入时完全确定）。外部调用方传入的 delivery 契约会合并进交付物，
保证既有外部验收要求不丢。

写者从严、读者宽容：``build_brief`` 产出完整形状；``validate_brief``
是写前 fail-closed 校验，返回稳定违规码列表（空 = 通过）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from .base import Contract

__all__ = [
    "BRIEF_SCHEMA",
    "TASK_TYPES",
    "RUBRIC_DIMENSIONS",
    "TaskBrief",
    "build_brief",
    "validate_brief",
    "brief_to_markdown",
    "brief_prompt_text",
    "brief_summary",
]

BRIEF_SCHEMA = "task_brief_v1"

#: 任务类型词表。不是"阶段"，而是"这一单最终交付什么"。
TASK_TYPES = (
    "code_change",   # 改代码 / 修 bug / 重构 / 升级
    "build_tool",    # 做一个工具 / 应用 / 服务 / 系统
    "research",      # 调研 / 对比 / 评估 / 综述
    "analysis",      # 数据分析 / 指标 / 报表
    "doc",           # 文档 / 手册 / 教程
    "automation",    # 自动化流程 / 批处理 / 定时任务
    "ops",           # 部署 / 运维 / 配置 / 监控
    "design",        # 架构 / 方案 / 接口设计
    "general",       # 无法归类时的通用交付
)

#: 通用质量维度（所有任务类型都适用）。type-specific 维度追加在后面。
RUBRIC_DIMENSIONS = (
    "correctness",
    "completeness",
    "verification",
    "usability",
    "honesty",
)

_TYPE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "code_change": (
        "修复", "修 bug", "bug", "报错", "重构", "升级", "优化", "迁移",
        "实现", "新增", "接入", "改造", "fix", "refactor", "upgrade",
        "migrate", "patch", "implement", "debug",
    ),
    "build_tool": (
        "做一个", "做个", "开发一个", "开发", "构建一个", "搭建", "新建",
        "工具", "应用", "系统", "平台", "网站", "cli", "脚本", "机器人",
        "bot", "tool", "app", "service", "build", "create",
    ),
    "research": (
        "调研", "研究", "对比", "比较", "评估", "综述", "论文", "调查",
        "竞品", "可行性", "research", "survey", "compare", "evaluate",
        "benchmark", "review",
    ),
    "analysis": (
        "分析", "统计", "指标", "报表", "可视化", "数据", "洞察",
        "analyze", "analysis", "metric", "dashboard", "dataset",
    ),
    "doc": (
        "文档", "说明书", "手册", "教程", "指南", "readme", "wiki",
        "documentation", "guide", "manual", "tutorial",
    ),
    "automation": (
        "自动化", "定时", "批量", "流水线", "工作流", "pipeline",
        "automate", "workflow", "batch", "cron", "schedule",
    ),
    "ops": (
        "部署", "运维", "配置", "监控", "备份", "恢复", "安装", "上线",
        "deploy", "ops", "monitor", "backup", "install", "configure",
    ),
    "design": (
        "架构", "设计", "方案", "原型", "接口设计", "数据模型",
        "architecture", "design", "prototype", "schema",
    ),
}

#: 约束句提取：句子含这些词才视为"用户明确提出的约束"。
_CONSTRAINT_RE = re.compile(
    r"必须|不要|不能|不得|禁止|仅|只|限制|不超过|至少|要求|兼容|"
    r"使用|采用|保留|避免|不许|务必|"
    r"\bmust\b|\bshould\b|\bwithout\b|\bonly\b|\bno\s+\w+|\buse\s+\w+|"
    r"\bkeep\b|\bavoid\b",
    re.I,
)
_CLAUSE_SPLIT = re.compile(r"[。；;！!？?\n]+")
_TITLE_CAP = 48
_MAX_CONSTRAINTS = 10
_MAX_CLAUSE = 180
#: 用户目标里的结构化分区（【项目事实】【硬性交付物】【过程与质量要求】…）
#: 与编号条目：确定性抽取成 brief 的显式交付物/事实/期望，避免长 objective
#: 在提示词里被截断后丢掉真正约束，也避免通用模板交付物盖过用户原话。
_SECTION_RE = re.compile(r"【([^】\n]{2,40})】")
_ITEM_RE = re.compile(r"^\s*(?:\d+\s*[.、)）]|[-*•])\s+(.+)$")
_DELIVERABLE_BLOCK_RE = re.compile(r"交付物|交付清单|产出物|交付内容|deliverable", re.I)
_FACT_BLOCK_RE = re.compile(r"事实|背景|现状|context|fact", re.I)
_REQ_BLOCK_RE = re.compile(r"要求|约束|质量|标准|风格|受众|注意|过程|原则|规范|边界|限制")
_EXPERIENCE_RE = re.compile(
    r"吸引|好用|好看|好听|优秀|效果|质量|易懂|看懂|清晰|流畅|质感|美感|观感|"
    r"传播|受众|观众|读者|体验|风格|文案|介绍|讲解|演示|视频|海报|封面|宣传|"
    r"发布|排版|视觉|语气|口吻|AI\s*味|ai\s*味")
_EXPECTATION_RE = re.compile(
    r"目的|为了|让人|快速|易懂|看懂|吸引|希望|优先|最好|优秀|高质量|风格|"
    r"语气|口吻|不要|避免|拒绝|受众|观众|读者|体验|效果|只要|中文版|最后交给|"
    r"必须以|必须让人")
_MAX_EXPECTATIONS = 12
_MAX_FACTS = 16
_MAX_DELIVERABLE_TEXT = 1200

_TYPE_DELIVERABLES: dict[str, list[dict]] = {
    "code_change": [
        {"id": "d1", "name": "变更产物", "required": True,
         "description": "完成目标所需的代码/配置修改，范围与任务书一致",
         "acceptance": "变更文件存在、可定位，且相关测试或验收命令通过"},
        {"id": "d2", "name": "验证证据", "required": True,
         "description": "可复现的测试/验收命令与真实结果",
         "acceptance": "至少一条可执行验收命令返回成功并记录在 evidence.json"},
        {"id": "d3", "name": "变更与使用说明", "required": True,
         "description": "改了什么、如何验证、兼容性影响与限制",
         "acceptance": "汇总报告包含结论/交付物/验证/限制四节且与证据一致"},
    ],
    "build_tool": [
        {"id": "d1", "name": "可运行产物", "required": True,
         "description": "可直接运行/打开的核心工具或应用",
         "acceptance": "按使用说明启动后能完成目标描述的核心动作"},
        {"id": "d2", "name": "使用说明", "required": True,
         "description": "安装/启动/输入输出/最小示例",
         "acceptance": "新用户照说明可复现一次完整使用"},
        {"id": "d3", "name": "验证证据", "required": True,
         "description": "端到端运行或测试的真实结果",
         "acceptance": "至少一条运行级验收命令返回成功并记录在 evidence.json"},
        {"id": "d4", "name": "限制与风险", "required": True,
         "description": "交付说明/汇总报告中的已知边界、未完成项与使用风险"
                        "（内部披露，不是主交付物正文的免责声明）",
         "acceptance": "汇总报告/交付说明的「限制」节明确写出；"
                       "除非用户要求，不把自我审查式免责写进面向受众的主交付物"},
    ],
    "research": [
        {"id": "d1", "name": "调研报告", "required": True,
         "description": "结构化的结论、依据与对比",
         "acceptance": "每个关键结论都有可核对的来源或证据"},
        {"id": "d2", "name": "来源清单", "required": True,
         "description": "引用来源/文件/数据的位置",
         "acceptance": "来源可定位、可复核，不编造出处"},
        {"id": "d3", "name": "建议与限制", "required": True,
         "description": "可执行的建议、适用条件与不确定性",
         "acceptance": "汇总报告给出明确建议并写明限制"},
    ],
    "analysis": [
        {"id": "d1", "name": "分析结果", "required": True,
         "description": "数据、指标与核心结论",
         "acceptance": "结论可由数据与脚本复算"},
        {"id": "d2", "name": "方法与复现", "required": True,
         "description": "统计口径、处理步骤与脚本",
         "acceptance": "按步骤可复现同一结果"},
        {"id": "d3", "name": "结论与限制", "required": True,
         "description": "结论、假设与数据局限",
         "acceptance": "汇总报告写明限制与未覆盖范围"},
    ],
    "doc": [
        {"id": "d1", "name": "文档产物", "required": True,
         "description": "完成目标所需的文档/手册/指南",
         "acceptance": "文档文件存在且覆盖任务书要求的主题"},
        {"id": "d2", "name": "准确性与链接校验", "required": True,
         "description": "描述与现状一致，示例可运行、链接有效",
         "acceptance": "文档中引用的路径/命令/链接可核对"},
        {"id": "d3", "name": "使用示例与限制", "required": True,
         "description": "最小可用示例与已知限制",
         "acceptance": "示例可照做，限制在报告中写明"},
    ],
    "automation": [
        {"id": "d1", "name": "自动化流程", "required": True,
         "description": "可重复执行的脚本/流水线/配置",
         "acceptance": "按说明运行一次可完成预期动作"},
        {"id": "d2", "name": "运行与回滚说明", "required": True,
         "description": "如何触发、如何停止、如何回滚",
         "acceptance": "说明覆盖运行、失败处理与回滚"},
        {"id": "d3", "name": "验证证据", "required": True,
         "description": "试运行或断言的真实结果",
         "acceptance": "至少一条可执行验收命令返回成功并记录在 evidence.json"},
    ],
    "ops": [
        {"id": "d1", "name": "配置/部署变更", "required": True,
         "description": "完成目标所需的环境或配置改动",
         "acceptance": "变更可定位、可复现"},
        {"id": "d2", "name": "验证与回滚", "required": True,
         "description": "变更后的验证步骤与失败回滚路径",
         "acceptance": "验证命令通过，回滚步骤明确"},
        {"id": "d3", "name": "操作说明", "required": True,
         "description": "执行步骤、影响范围与注意事项",
         "acceptance": "接手人可按说明操作"},
    ],
    "design": [
        {"id": "d1", "name": "设计方案", "required": True,
         "description": "架构/接口/数据模型设计及边界",
         "acceptance": "方案覆盖目标与约束，边界清晰"},
        {"id": "d2", "name": "关键决策与权衡", "required": True,
         "description": "备选方案、取舍理由与风险",
         "acceptance": "每个关键决策有理由与代价说明"},
        {"id": "d3", "name": "落地与验收路径", "required": True,
         "description": "如何实现、如何验证达成目标",
         "acceptance": "给出可执行的实施与验收步骤"},
    ],
    "general": [
        {"id": "d1", "name": "主要交付物", "required": True,
         "description": "直接满足目标的产物",
         "acceptance": "产物存在、可定位、覆盖目标"},
        {"id": "d2", "name": "验证证据", "required": True,
         "description": "可复现的验证命令与结果",
         "acceptance": "至少一条可执行验收命令返回成功并记录在 evidence.json"},
        {"id": "d3", "name": "使用与交接说明", "required": True,
         "description": "如何使用、如何复现、有哪些限制",
         "acceptance": "汇总报告包含结论/交付物/验证/限制四节"},
    ],
}

_COMMON_RUBRIC: list[dict] = [
    {"dimension": "correctness", "label": "正确性",
     "bar": "交付物满足任务书目标与约束，关键断言有可核对证据"},
    {"dimension": "completeness", "label": "完整性",
     "bar": "任务书列出的交付物全部产出且可定位"},
    {"dimension": "verification", "label": "可验证性",
     "bar": "有可执行、能失败的验收命令与真实结果，不以自述代替"},
    {"dimension": "usability", "label": "可用性",
     "bar": "用户可按说明直接使用、复现或接手"},
    {"dimension": "honesty", "label": "诚实性",
     "bar": "未验证项、限制与风险在交付报告/说明中明确写出，不夸大；"
            "主交付物正文按受众与目标组织，不把内部风险披露/自我免责塞进成品"},
]

#: 当目标含受众/质量/观感/风格要求时追加的体验 rubric（通用，不绑定产物类型）：
#: 把「效果好」变成方案与自检里可复核的要求，而不是只看格式存在。
_EXPERIENCE_RUBRIC: dict = {
    "dimension": "experience", "label": "体验与受众效果",
    "bar": "目标含受众/质量/观感/风格要求时：方案写明目标受众、核心信息或功能目标与"
           "对标标准，交付前给出按产物类型的可复核质量自检（如音视频的响度/削波/"
           "静音/节奏与抽样观看听审、界面与文档的可读/一致/可用性等）；"
           "不能只靠格式或文件存在证明效果好，也不得让内部术语/自我免责淹没用户目标",
}

_TYPE_RUBRIC: dict[str, list[dict]] = {
    "code_change": [
        {"dimension": "maintainability", "label": "可维护性",
         "bar": "改动集中、复用现有能力、有测试或验收覆盖"},
    ],
    "build_tool": [
        {"dimension": "maintainability", "label": "可维护性",
         "bar": "结构清晰、边界明确、有可重复的验证方式"},
    ],
    "research": [
        {"dimension": "sourcing", "label": "来源可核对",
         "bar": "关键结论有可追溯来源或数据依据"},
        {"dimension": "actionability", "label": "可执行性",
         "bar": "给出明确建议或下一步，并说明适用条件"},
    ],
    "analysis": [
        {"dimension": "reproducibility", "label": "可复现性",
         "bar": "口径、步骤与脚本足以复算同一结果"},
    ],
    "doc": [
        {"dimension": "accuracy", "label": "准确性",
         "bar": "描述与代码/现状一致，示例可运行"},
    ],
    "automation": [
        {"dimension": "safety", "label": "安全可回滚",
         "bar": "变更可验证、可停止、可回滚，不破坏现有能力"},
    ],
    "ops": [
        {"dimension": "safety", "label": "安全可回滚",
         "bar": "变更可验证、可回滚，不破坏现有能力"},
    ],
    "design": [
        {"dimension": "feasibility", "label": "可落地性",
         "bar": "方案有明确边界、依赖与验收路径"},
    ],
    "general": [],
}

_DEFAULT_CONSTRAINTS = (
    "在现有项目与运行环境内交付，不引入未授权的外部依赖",
    "不破坏现有可用功能；如有破坏性变更必须在限制中说明",
)

_DEFAULT_ASSUMPTIONS = (
    "用户未逐项指定实现方式：按当前项目/环境的标准做法推进",
    "无法实时向用户确认的细节采用任务书中的默认假设，并记录在案",
    "验收以可复现证据为准，不以执行者自述为准",
)

_DEFAULT_CLARIFICATIONS = (
    {"question": "目标未指定运行/技术环境？",
     "default_assumption": "沿用当前仓库与系统环境（跨平台优先、标准库优先）",
     "blocking": False},
    {"question": "目标未指定量化验收阈值？",
     "default_assumption": "按质量评分标准全部达标，并附可复现验收证据",
     "blocking": False},
    {"question": "目标未指定交付形式？",
     "default_assumption": "可运行/可阅读的产物 + 使用说明 + 验证与限制报告",
     "blocking": False},
)

_DOD = (
    "任务书列出的必需交付物全部产出，并可在交付包或工作区定位",
    "验收命令已真实执行且结果为通过（evidence.json 可核对）",
    "汇总报告包含 结论/交付物/验证/限制 四节，且内容与证据一致",
    "限制与未验证项在交付报告/说明中明确写出，无隐瞒"
    "（内部报告 ≠ 面向受众的主交付物正文）",
    "用户明确提出的质量/受众/风格要求有可复核证据（如适用）",
    "最终交付经独立终审（F1）通过",
)


@dataclass(frozen=True)
class TaskBrief(Contract):
    """任务书数据形状。字段全部带默认值，历史文件可容忍缺字段。"""

    schema: str = BRIEF_SCHEMA
    title: str = ""
    objective: str = ""
    task_type: str = "general"
    deliverables: list = field(default_factory=list)
    constraints: list = field(default_factory=list)
    non_goals: list = field(default_factory=list)
    assumptions: list = field(default_factory=list)
    clarifications: list = field(default_factory=list)
    quality_rubric: list = field(default_factory=list)
    definition_of_done: list = field(default_factory=list)
    facts: list = field(default_factory=list)
    user_expectations: list = field(default_factory=list)
    source: str = "deterministic"
    created_at: str = ""


def _clean(text) -> str:
    return " ".join(str(text or "").split()).strip()


def _title(goal: str) -> str:
    first = re.split(r"[。；;！!？?\n]", goal.strip())[0].strip()
    text = first or goal.strip()
    if len(text) > _TITLE_CAP:
        return text[: _TITLE_CAP - 1].rstrip() + "…"
    return text


def detect_task_type(goal: str) -> str:
    """按关键词命中数判定任务类型；同分按词表顺序优先。"""
    text = str(goal or "").lower()
    best, best_hits = "general", 0
    for kind in TASK_TYPES:
        if kind == "general":
            continue
        hits = sum(1 for kw in _TYPE_KEYWORDS.get(kind, ())
                   if kw.lower() in text)
        if hits > best_hits:
            best, best_hits = kind, hits
    return best


def extract_constraints(goal: str) -> list[str]:
    """从目标原文提取用户明确写出的约束句（不臆造、不改写）。"""
    out: list[str] = []
    for sentence in _CLAUSE_SPLIT.split(str(goal or "")):
        sentence = _clean(sentence)
        if not sentence or sentence.startswith("【"):
            continue
        match = _CONSTRAINT_RE.search(sentence)
        if not match:
            continue
        # 去掉约束标记之前的铺垫（"帮我做一个……工具，必须跨平台" → "必须跨平台"）。
        head = sentence[:match.start()]
        cut = max(head.rfind("，"), head.rfind(","), head.rfind("："),
                  head.rfind(":"))
        text = sentence[cut + 1:].strip() if cut >= 0 else sentence
        if not text or len(text) > _MAX_CLAUSE:
            continue
        # 结构化分区里的括号说明被句子切分后会留下孤立半句（如「…原因）」），
        # 不是独立约束，跳过避免污染约束清单。
        if text.count("（") != text.count("）") or text.count("(") != text.count(")"):
            continue
        if text not in out:
            out.append(text)
        if len(out) >= _MAX_CONSTRAINTS:
            break
    return out


def _goal_blocks(goal: str) -> list[tuple[str, str]]:
    """抽取【标题】分区及正文（到下一个【】/空行段落/文末）；确定性、不改写。"""
    lines = str(goal or "").splitlines()
    out: list[tuple[str, str]] = []
    title: str | None = None
    body: list[str] = []

    def flush() -> None:
        if title is not None:
            text = "\n".join(body).strip().strip("：:").strip()
            out.append((title, text))

    for i, raw in enumerate(lines):
        stripped = raw.strip()
        m = _SECTION_RE.search(stripped) if stripped.startswith("【") else None
        if m and m.start() == 0:
            flush()
            title, body = m.group(1).strip(), []
            rest = stripped[m.end():].strip()
            if rest:
                body.append(rest)
            continue
        if title is not None and not stripped:
            nxt = next((x.strip() for x in lines[i + 1:] if x.strip()), "")
            if nxt and not _ITEM_RE.match(nxt) and not nxt.startswith("【"):
                flush()
                title, body = None, []
                continue
        if title is not None:
            body.append(raw)
    flush()
    return out


def _block_items(body: str) -> list[str]:
    """分区正文 → 条目：支持 1./-/* 列表与多行续写；无列表标记时按行切。"""
    items: list[str] = []
    cur: list[str] = []
    for raw in str(body or "").splitlines():
        line = raw.strip()
        if not line:
            if cur:
                items.append(" ".join(cur))
                cur = []
            continue
        m = _ITEM_RE.match(raw)
        if m:
            if cur:
                items.append(" ".join(cur))
            cur = [m.group(1).strip()]
        else:
            cur.append(line)
    if cur:
        items.append(" ".join(cur))
    if not items:
        items = [ln.strip() for ln in str(body or "").splitlines() if ln.strip()]
    return [x for x in (_clean(i) for i in items) if x]


def _deliverable_name(text: str, idx: int) -> str:
    """交付物条目第一句作短名（「主成片：…」→「主成片」），限 40 字。"""
    head = re.split(r"[：:。；;\n，,]|[（(]", text, maxsplit=1)[0].strip()
    name = head if len(head) >= 2 else text
    if len(name) > 40:
        name = name[:39].rstrip() + "…"
    return name or f"交付物 {idx}"


def _explicit_deliverables(blocks: list[tuple[str, str]]) -> list[dict]:
    """从【交付物…】分区抽取用户显式交付物；未声明则返回空（走类型模板兜底）。"""
    rows: list[dict] = []
    for title, body in blocks:
        if not _DELIVERABLE_BLOCK_RE.search(title):
            continue
        for idx, item in enumerate(_block_items(body), len(rows) + 1):
            text = item[:_MAX_DELIVERABLE_TEXT]
            rows.append({
                "id": f"d{len(rows) + 1}",
                "name": _deliverable_name(text, idx),
                "required": True,
                "description": text,
                "acceptance": "满足本项描述的全部明确要求，并提供可复核证据",
                "source": "user_goal",
            })
            if len(rows) >= 12:
                return rows
    return rows


def _outer_text(goal: str) -> str:
    """去掉【…】分区后的普通正文（目标/受众/质量期望句通常在这里）。"""
    lines = str(goal or "").splitlines()
    out: list[str] = []
    title: str | None = None
    for i, raw in enumerate(lines):
        stripped = raw.strip()
        m = _SECTION_RE.search(stripped) if stripped.startswith("【") else None
        if m and m.start() == 0:
            title = m.group(1).strip()
            continue
        if title is not None and not stripped:
            nxt = next((x.strip() for x in lines[i + 1:] if x.strip()), "")
            if nxt and not _ITEM_RE.match(nxt) and not nxt.startswith("【"):
                title = None
                continue
        if title is None and stripped:
            out.append(stripped)
    return _clean("\n".join(out))


def extract_goal_blocks(goal: str) -> tuple[list[dict], list[str], list[str]]:
    """把结构化目标拆成 (显式交付物, 事实约束, 用户期望/质量风格要求)。

    只做确定性抽取与去重，不改写用户原话；没有【】分区时取「空/空/空」，
    由调用方保留模板兜底与 objective 原文。
    """
    blocks = _goal_blocks(goal)
    deliverables = _explicit_deliverables(blocks)
    facts: list[str] = []
    expectations: list[str] = []
    seen_e: set[str] = set()
    for title, body in blocks:
        if _DELIVERABLE_BLOCK_RE.search(title):
            continue
        items = _block_items(body)
        if _FACT_BLOCK_RE.search(title):
            target, cap = facts, _MAX_FACTS
        elif _REQ_BLOCK_RE.search(title):
            target, cap = expectations, _MAX_EXPECTATIONS
        else:
            target, cap = facts, _MAX_FACTS
        for item in items:
            text = item[:500]
            if text and text not in target and len(target) < cap:
                target.append(text)
    outer = _outer_text(goal)
    for sentence in _CLAUSE_SPLIT.split(outer):
        s = _clean(sentence)
        if not s or len(s) > 300 or not _EXPECTATION_RE.search(s):
            continue
        if s in seen_e or s in expectations:
            continue
        seen_e.add(s)
        expectations.append(s)
        if len(expectations) >= _MAX_EXPECTATIONS:
            break
    return deliverables, facts, expectations


_DELIVERY_META_KEYS = {"intake_cutover", "source_epic", "milestone",
                       "project", "open_ended"}


def _requirement_rows(reqs) -> list[tuple[str, str, str]]:
    """requirements 列表 → (rid, text, acceptance) 行；dict 与纯 str 两种形态。"""
    rows: list[tuple[str, str, str]] = []
    for i, req in enumerate(reqs, 1):
        if isinstance(req, dict):
            rid = _clean(req.get("id")) or f"req-{i}"
            text = _clean(req.get("text")) or _clean(req.get("name"))
            cmd = _clean(req.get("cmd"))
            if text:
                rows.append((rid, text, cmd or text))
        elif isinstance(req, str) and req.strip():
            rows.append((f"req-{i}", _clean(req), _clean(req)))
    return rows


def _delivery_field_rows(delivery: dict) -> list[tuple[str, str, str]]:
    """非 requirements 形态的 delivery：把非元数据的非空字符串字段当交付物。"""
    rows: list[tuple[str, str, str]] = []
    for key, value in delivery.items():
        k = _clean(key)
        if not k or k in _DELIVERY_META_KEYS:
            continue
        if isinstance(value, str) and value.strip():
            rows.append((k, _clean(value), _clean(value)))
    return rows


def _append_external_rows(deliverables: list[dict],
                          rows: list[tuple[str, str, str]]) -> list[dict]:
    """把外部需求行去重（ext:<rid>）后追加为 external 交付物。"""
    known = {d.get("id") for d in deliverables if isinstance(d, dict)}
    merged = [dict(d) for d in deliverables if isinstance(d, dict)]
    for rid, text, acceptance in rows:
        did = f"ext:{rid}"
        if did in known:
            continue
        merged.append({
            "id": did, "name": text[:80], "required": True,
            "description": text,
            "acceptance": acceptance,
            "external": True,
        })
    return merged


def _merge_delivery(deliverables: list[dict], delivery) -> list[dict]:
    """把外部交付契约里的 requirements 合并成交付物（保持向后兼容）。"""
    if not isinstance(delivery, dict):
        return deliverables
    reqs = delivery.get("requirements")
    if isinstance(reqs, list):
        rows = _requirement_rows(reqs)
    else:
        rows = _delivery_field_rows(delivery)
    if not rows:
        return deliverables
    return _append_external_rows(deliverables, rows)


def build_brief(goal: str, *, delivery=None, task_type: str = "",
                now: str = "") -> dict:
    """确定性构建任务书（不调用模型、不读文件）。"""
    raw = str(goal or "").strip()
    kind = task_type if task_type in TASK_TYPES else detect_task_type(raw)
    constraints = extract_constraints(raw)
    if not constraints:
        constraints = list(_DEFAULT_CONSTRAINTS)
    explicit, facts, expectations = extract_goal_blocks(raw)
    # 用户显式列出交付物时以用户原话为准；类型模板只在未声明时兜底，
    # 避免「做视频」被塞进「可运行产物/使用说明」这类无关模板合同。
    deliverables = explicit or [dict(x) for x in _TYPE_DELIVERABLES.get(
        kind, _TYPE_DELIVERABLES["general"])]
    deliverables = _merge_delivery(deliverables, delivery)
    rubric = [dict(x) for x in _COMMON_RUBRIC] + [
        dict(x) for x in _TYPE_RUBRIC.get(kind, [])]
    if _EXPERIENCE_RE.search(raw):
        rubric.append(dict(_EXPERIENCE_RUBRIC))
    clarifications = [dict(x) for x in _DEFAULT_CLARIFICATIONS]
    if isinstance(delivery, dict) and delivery.get("open_ended"):
        clarifications.append({
            "question": "开放性目标如何判定真正达成？",
            "default_assumption": "以可观察现实结果与独立验收证据为准，不以文件存在为准",
            "blocking": False,
        })
    created = now or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return {
        "schema": BRIEF_SCHEMA,
        "title": _title(raw) or "未命名目标",
        "objective": raw,
        "task_type": kind,
        "deliverables": deliverables,
        "constraints": constraints,
        "non_goals": [
            "任务书未明确要求、且对达成目标非必需的范围扩展",
            "未经授权的账号、付费或对外发布动作",
        ],
        "assumptions": list(_DEFAULT_ASSUMPTIONS),
        "clarifications": clarifications,
        "quality_rubric": rubric,
        "definition_of_done": list(_DOD),
        "facts": facts,
        "user_expectations": expectations,
        "source": "deterministic+delivery" if (
            isinstance(delivery, dict) and delivery) else "deterministic",
        "created_at": created,
    }


def _deliverable_problems(deliverables) -> list[str]:
    """校验交付物列表：非空 list，逐条校验 id 非空/不重复、name、acceptance。"""
    if not isinstance(deliverables, list) or not deliverables:
        return ["deliverables.empty"]
    bad: list[str] = []
    seen: set[str] = set()
    for i, row in enumerate(deliverables, 1):
        if not isinstance(row, dict):
            bad.append(f"deliverables[{i}].not_dict")
            continue
        did = _clean(row.get("id"))
        if not did:
            bad.append(f"deliverables[{i}].id.empty")
        elif did in seen:
            bad.append(f"deliverables[{i}].id.duplicate")
        else:
            seen.add(did)
        if not _clean(row.get("name")):
            bad.append(f"deliverables[{i}].name.empty")
        if not _clean(row.get("acceptance")):
            bad.append(f"deliverables[{i}].acceptance.empty")
    return bad


def _rubric_problems(rubric) -> list[str]:
    """校验评分卡：非空 list，逐条要求 dimension 与 bar 均非空。"""
    if not isinstance(rubric, list) or not rubric:
        return ["quality_rubric.empty"]
    bad: list[str] = []
    for i, row in enumerate(rubric, 1):
        if not isinstance(row, dict):
            bad.append(f"quality_rubric[{i}].not_dict")
        elif not _clean(row.get("dimension")) or not _clean(row.get("bar")):
            bad.append(f"quality_rubric[{i}].incomplete")
    return bad


def _list_field_problems(brief: dict, keys) -> list[str]:
    """constraints/non_goals/assumptions/clarifications 必须是 list。"""
    bad: list[str] = []
    for key in keys:
        if not isinstance(brief.get(key), list):
            bad.append(f"{key}.not_list")
    return bad


def validate_brief(brief) -> list[str]:
    """fail-closed 校验：返回稳定违规码列表（空 = 通过）。"""
    if not isinstance(brief, dict):
        return ["brief.not_dict"]
    bad: list[str] = []
    if _clean(brief.get("schema")) != BRIEF_SCHEMA:
        bad.append("schema.invalid")
    if not _clean(brief.get("objective")):
        bad.append("objective.empty")
    if _clean(brief.get("task_type")) not in TASK_TYPES:
        bad.append("task_type.invalid")
    bad.extend(_deliverable_problems(brief.get("deliverables")))
    bad.extend(_rubric_problems(brief.get("quality_rubric")))
    dod = brief.get("definition_of_done")
    if not isinstance(dod, list) or not dod:
        bad.append("definition_of_done.empty")
    bad.extend(_list_field_problems(
        brief, ("constraints", "non_goals", "assumptions", "clarifications")))
    for key in ("facts", "user_expectations"):
        if key in brief and not isinstance(brief.get(key), list):
            bad.append(f"{key}.not_list")
    return bad


def brief_summary(brief) -> dict:
    """紧凑摘要（控制台/事件/交付 manifest 用）。"""
    if not isinstance(brief, dict) or not brief:
        return {}
    return {
        "title": _clean(brief.get("title"))[:120],
        "task_type": _clean(brief.get("task_type")),
        "source": _clean(brief.get("source")),
        "deliverable_count": len(brief.get("deliverables") or []),
        "deliverables": [
            {"id": _clean(x.get("id")), "name": _clean(x.get("name"))[:80]}
            for x in (brief.get("deliverables") or []) if isinstance(x, dict)
        ][:12],
        "rubric": [
            {"dimension": _clean(x.get("dimension")),
             "label": _clean(x.get("label")),
             "bar": _clean(x.get("bar"))[:160]}
            for x in (brief.get("quality_rubric") or []) if isinstance(x, dict)
        ][:12],
        "assumption_count": len(brief.get("assumptions") or []),
        "clarification_count": len(brief.get("clarifications") or []),
        "facts_count": len(brief.get("facts") or []),
        "expectation_count": len(brief.get("user_expectations") or []),
    }


def _cell(value, limit: int = 120) -> str:
    text = _clean(value).replace("|", "\\|")
    return text[:limit] + ("…" if len(text) > limit else "")


def _md_deliverable_rows(b: dict) -> list[str]:
    """交付物表格的数据行（表头由 brief_to_markdown 负责）。"""
    rows: list[str] = []
    for d in b.get("deliverables") or []:
        if not isinstance(d, dict):
            continue
        rows.append(
            f"| {_cell(d.get('id'), 24)} | {_cell(d.get('name'), 60)} "
            f"| {_cell(d.get('description'), 120)} "
            f"| {_cell(d.get('acceptance'), 140)} |")
    return rows


def _md_bullet_section(title: str, items, empty_line: str,
                       item_prefix: str = "- ") -> list[str]:
    """统一的「标题 + 项目符号列表 + 空列表兜底」章节。

    empty_line 是列表为空时的完整行（已含列表前缀），与原内联 `or` 一致。
    """
    rows = [f"{item_prefix}{_clean(x)}" for x in (items or [])]
    return ["", f"## {title}", ""] + (rows or [empty_line])


def _md_clarifications(b: dict) -> list[str]:
    """待澄清问题章节；无有效行时给「（无）」。"""
    lines = ["", "## 待澄清问题（不阻塞，已采用默认答案）", ""]
    clar = b.get("clarifications") or []
    if clar:
        for row in clar:
            if not isinstance(row, dict):
                continue
            lines.append(f"- {_clean(row.get('question'))} → 默认："
                         f"{_clean(row.get('default_assumption'))}")
    else:
        lines.append("- （无）")
    return lines


def _md_rubric(b: dict) -> list[str]:
    """质量评分标准表格章节。"""
    lines = ["", "## 质量评分标准（Rubric）", "",
             "| 维度 | 达标线 |", "|---|---|"]
    for row in b.get("quality_rubric") or []:
        if not isinstance(row, dict):
            continue
        label = _clean(row.get("label"))
        dim = _clean(row.get("dimension"))
        name = f"{label}（{dim}）" if label else dim
        lines.append(f"| {_cell(name, 80)} | {_cell(row.get('bar'), 160)} |")
    return lines


def brief_to_markdown(brief) -> str:
    """人读任务书（落盘 BRIEF.md / 交付包 BRIEF.md）。"""
    b = brief if isinstance(brief, dict) else {}
    lines = [
        f"# 任务书 · {_clean(b.get('title')) or '未命名目标'}",
        "",
        f"> 类型：`{_clean(b.get('task_type')) or 'general'}` ｜ "
        f"来源：{_clean(b.get('source')) or 'deterministic'} ｜ "
        f"生成：{_clean(b.get('created_at'))}",
        "",
        "## 目标",
        "",
        _clean(b.get("objective")) or "（空）",
        "",
        "## 交付物",
        "",
        "| ID | 交付物 | 说明 | 验收标准 |",
        "|---|---|---|---|",
    ]
    lines += _md_deliverable_rows(b)
    lines += _md_bullet_section("约束", b.get("constraints"),
                                "- （无显式约束）")
    if b.get("facts"):
        lines += _md_bullet_section(
            "用户给定事实（内容必须准确，不得遗漏或编造）", b.get("facts"),
            "- （无）")
    if b.get("user_expectations"):
        lines += _md_bullet_section(
            "用户期望与风格/质量要求（逐条落实）", b.get("user_expectations"),
            "- （无）")
    lines += _md_bullet_section("非目标", b.get("non_goals"), "- （无）")
    lines += _md_bullet_section(
        "默认假设（无法实时确认时按此推进）", b.get("assumptions"),
        "- （无）")
    lines += _md_clarifications(b)
    lines += _md_rubric(b)
    lines += _md_bullet_section(
        "完成定义（Definition of Done）", b.get("definition_of_done"),
        "- （无）", item_prefix="- [ ] ")
    lines.append("")
    return "\n".join(lines)


def _prompt_deliverables_section(brief: dict):
    """交付物合同节（最多 10 条）；无有效交付物返回 None。"""
    dels = [d for d in (brief.get("deliverables") or [])
            if isinstance(d, dict)]
    if not dels:
        return None
    rows = []
    for d in dels[:10]:
        name = _clean(d.get("name"))
        desc = _clean(d.get("description"))
        acc = _clean(d.get("acceptance"))
        prefix = name + "："
        if name and desc.startswith(prefix):
            desc = desc[len(prefix):].strip()
        desc = desc.rstrip("。；; ")
        if len(desc) > 220:
            desc = desc[:219].rstrip() + "…"
        tail = "" if not acc or acc == desc else f"；验收：{acc}"
        rows.append(f"- [{_clean(d.get('id'))}] {name}：{desc}{tail}")
    return ("交付物（逐条对齐）", "\n".join(rows), 62)


def _prompt_list_section(brief: dict, key: str, label: str, weight: int,
                         limit: int = 10):
    """约束/非目标/假设/DoD 这类字符串列表节；过滤空白后为空则 None。"""
    rows = [str(x) for x in (brief.get(key) or []) if str(x).strip()]
    if not rows:
        return None
    return (label, "；".join(_clean(x) for x in rows[:limit]), weight)


def _prompt_rubric_section(brief: dict):
    """质量评分节（最多 8 条）；无有效行返回 None。"""
    rubric = [r for r in (brief.get("quality_rubric") or [])
              if isinstance(r, dict)]
    if not rubric:
        return None
    return ("质量评分标准", "；".join(
        f"{_clean(r.get('label')) or _clean(r.get('dimension'))}="
        f"{_clean(r.get('bar'))}" for r in rubric[:8]), 12)


def _prompt_clarifications_section(brief: dict):
    """待澄清节（最多 6 条）；无有效行返回 None。"""
    clar = [r for r in (brief.get("clarifications") or [])
            if isinstance(r, dict)]
    if not clar:
        return None
    return ("待澄清（已采用默认答案）", "；".join(
        # 避免「目标：」锚点串线（见 objective 注释）。
        f"{_clean(r.get('question')).replace('目标：', '目标问题：')}→"
        f"{_clean(r.get('default_assumption'))}"
        for r in clar[:6]), 8)


def _fit_prompt_sections(sections: list[tuple[str, str, int]],
                         room: int) -> list[str]:
    """按优先级分配预算：高权章节先保完整，低优先级截断/省略并留痕。"""
    priced = [(i, label, f"{label}：{body}", weight)
              for i, (label, body, weight) in enumerate(sections)]
    if not priced:
        return []
    total = sum(len(text) for _, _, text, _ in priced) + len(priced) - 1
    if total <= room:
        return [text for _, _, text, _ in priced]
    # 每节先留最小可见预算（保留行首关键信息），剩余按权重贪心补满。
    alloc = {i: min(len(text), 56) for i, _, text, _ in priced}
    remaining = max(0, room - sum(alloc.values()) - len(priced) + 1)
    order = sorted(priced, key=lambda p: (-p[3], p[0]))
    for i, _, text, _ in order:
        if remaining <= 0:
            break
        add = min(len(text) - alloc[i], remaining)
        alloc[i] += add
        remaining -= add
    parts: list[str] = []
    for i, label, text, _ in priced:
        budget = alloc[i]
        if budget >= len(text):
            parts.append(text)
        elif budget < 40:
            continue
        else:
            parts.append(text[:budget - 22] + "…[截断，见 BRIEF.md]")
    if len(parts) < len(priced):
        missing = [label for i, label, _, _ in priced
                   if alloc[i] < 40]
        if missing:
            parts.append("省略章节（预算不足）：" + "、".join(missing)
                         + "（完整任务书见 BRIEF.md）")
    return parts


def brief_prompt_text(brief, limit: int = 2200) -> str:
    """给规划/执行/终审提示词的紧凑任务书（有界，章节预算装配）。

    合同章节（交付物验收/非目标/假设/DoD）优先于 objective 长文：
    objective 再长也不能把验收硬切掉。超预算逐节截断带标记，
    省略的节显式列出，不静默丢。
    """
    if not isinstance(brief, dict) or not brief:
        return ""
    limit = max(400, int(limit or 2200))
    # 不写 "目标：" 前缀：各提示词里 "目标：<unit goal>" 是 Unit 级锚点，
    # 任务书是 Topic 级合同；同前缀会让"按目标定位当前 Unit"的解析串线。
    objective = _clean(brief.get("objective"))
    sections: list[tuple[str, str, int]] = []  # (标题, 正文, 预算权重)
    dels_section = _prompt_deliverables_section(brief)
    if dels_section is not None:
        sections.append(dels_section)
    has_user_specifics = bool(brief.get("facts")
                              or brief.get("user_expectations"))
    for key, label, weight, cap in (
            ("facts", "用户给定事实（逐条核对，不得遗漏或编造）", 58, 12),
            ("user_expectations", "用户期望与风格/质量要求（逐条落实）", 52, 12),
            ("constraints", "约束", 36 if not has_user_specifics else 10, 10),
            ("non_goals", "不做范围", 8, 8),
            ("assumptions", "默认假设", 8, 8),
            ("definition_of_done", "完成定义 DoD", 10, 8)):
        if has_user_specifics and key in ("non_goals", "assumptions",
                                          "definition_of_done"):
            continue
        section = _prompt_list_section(brief, key, label, weight, cap)
        if section is not None:
            sections.append(section)
    rubric_section = _prompt_rubric_section(brief)
    if rubric_section is not None:
        label, body, _w = rubric_section
        sections.append((label, body, 20 if has_user_specifics else 12))
    clar_section = _prompt_clarifications_section(brief)
    if clar_section is not None and not has_user_specifics:
        sections.append(clar_section)
    header = f"任务类型：{_clean(brief.get('task_type'))}"
    # objective 长目标截断留标记；已抽取用户事实/期望时给合同节留更多预算。
    obj_budget = max(160, min(limit * 3 // 10, 520)
                     if has_user_specifics else limit * 3 // 10)
    if len(objective) > obj_budget:
        objective = objective[:obj_budget] + "…[objective 截断，完整见 BRIEF.md]"
    head = f"任务书 objective：{objective}\n{header}"
    room = max(80, limit - len(head) - 120)  # 省略说明预留
    parts = [head] + _fit_prompt_sections(sections, room)
    text = "\n".join(parts)
    if len(text) > limit:  # 兜底：仍超限只切尾部并留标记
        text = text[:limit - 24] + "\n…（完整任务书见 BRIEF.md）"
    return text
