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
    "DEPTH_TIERS",
    "RUBRIC_DIMENSIONS",
    "CONTRACT_STATES",
    "TaskBrief",
    "derive_depth_tier",
    "needs_root_recon",
    "build_brief",
    "commit_recon_brief",
    "validate_brief",
    "brief_to_markdown",
    "brief_prompt_text",
    "brief_summary",
]

BRIEF_SCHEMA = "task_brief_v1"
DEPTH_TIERS = ("lite", "medium", "heavy")
CONTRACT_STATES = ("provisional", "committed")
_HEAVY_WORDS = (
    "架构", "重构", "迁移", "平台", "系统", "多模块", "跨平台", "端到端",
    "全量", "部署", "集成", "发布", "升级", "批量", "流水线",
    "architecture", "refactor", "migrate", "platform", "end-to-end",
)
_LITE_WORDS = (
    "改一行", "错别字", "typo", "rename", "重命名", "单文件", "小改",
    "补充注释", "格式化", "只改", "fix typo",
)

#: 任务类型词表。不是"阶段"，而是"这一单最终交付什么"。
TASK_TYPES = (
    "code_change",   # 改代码 / 修 bug / 重构 / 升级
    "build_tool",    # 做一个工具 / 应用 / 服务 / 系统
    "perf",          # noqa: comment（语义由 _TYPE_KEYWORDS["perf"] 承载）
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
    "perf": (
        "性能", "性能测试", "性能优化", "基准测试", "压测", "benchmark",
        "performance", "throughput", "latency", "profiling",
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

_CONSTRAINT_RE = re.compile(
    r"必须|不要|不能|不得|禁止|仅|只|限制|不超过|至少|要求|兼容|"
    r"使用|采用|保留|避免|不许|务必|"
    r"\bmust\b|\bshould\b|\bwithout\b|\bonly\b|\bno\s+\w+|\buse\s+\w+|"
    r"\bkeep\b|\bavoid\b",
    re.I,
)
_CLAUSE_SPLIT = re.compile(r"[。；;！!？?\n]+")
_TITLE_CAP = 48
_MAX_CONSTRAINTS = 8
_MAX_CLAUSE = 180
#: 用户目标显式写了交付物清单（【交付物】/【硬性交付物】… + 编号/项目符号）时，
#: 用它替换类型通用模板交付物；只抽「要交什么」，不抽事实/流程/质量说教。
_SECTION_RE = re.compile(r"【([^】\n]{2,40})】")
_ITEM_RE = re.compile(r"^\s*(?:\d+\s*[.、)）]|[-*•])\s+(.+)$")
_DELIVERABLE_BLOCK_RE = re.compile(r"交付物|交付清单|产出物|交付内容|deliverable", re.I)
_MAX_DELIVERABLE_TEXT = 800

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
         "description": "已知边界、未完成项与使用风险",
         "acceptance": "汇总报告的「限制」节明确写出"},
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
        "perf": [
           {"id": "d1", "name": "同负载 before/after 测量", "required": True,
            "description": "记录优化前后在相同输入、环境与测量窗口下的样本与指标",
            "acceptance": "before/after 使用同一负载与条件，保存可复核的原始测量结果"},
           {"id": "d2", "name": "性能结论与不确定性", "required": True,
            "description": "给出差异、波动、测量边界与可复现步骤",
            "acceptance": "样本不稳定或负载不可比时明确标为 inconclusive，不宣称提升"},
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
     "bar": "未验证项、限制与风险明确写出，不夸大"},
]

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
    "perf": [
        {"dimension": "measurement_rigor", "label": "测量严谨性",
         "bar": "before/after 使用同一负载与条件；波动无法区分时结论为 inconclusive"},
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
    "限制与未验证项已明确写出，无隐瞒",
    "最终交付经独立终审（F1）通过",
)

_DEFAULT_DECISION_PRIORITY = (
    "先满足任务书验收标准并留下可复现证据",
    "兼容：不破坏既有行为、接口与数据",
    "健壮：失败显式、可恢复，不静默吞错",
    "可维护：最小改动、命名清晰、可测试",
)

_METRIC_BLOCK_KEYS = ("成功指标", "量化指标", "验收指标", "成功标准",
                      "量化验收", "验收阈值")
_PRIORITY_BLOCK_KEYS = ("决策优先级", "优先级", "取舍", "冲突处理")


def _extract_block_items(goal: str, keys) -> list[str]:
    """从【标题】分区里提取指定标题的条目；确定性、不改写。"""
    out: list[str] = []
    for title, body in _goal_blocks(goal):
        if not any(k in title for k in keys):
            continue
        for item in _block_items(body):
            text = _clean(item)
            if text and text not in out:
                out.append(text)
            if len(out) >= 8:
                return out
    return out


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
    success_metrics: list = field(default_factory=list)
    decision_priority: list = field(default_factory=list)
    source: str = "deterministic"
    created_at: str = ""
    source_policy: str = "internal_only"
    depth_tier: str = "medium"
    contract_state: str = "committed"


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


def derive_depth_tier(goal: str, *, task_type: str = "general",
                      deliverables=None) -> str:
    """Deterministic lite/medium/heavy tier from goal shape and deliverables."""
    text = str(goal or "").lower()
    count = len([d for d in (deliverables or []) if isinstance(d, dict)]) \
        if isinstance(deliverables, list) else 0
    if any(word in text for word in _HEAVY_WORDS) or len(text) >= 200 \
            or count >= 4:
        return "heavy"
    if any(word in text for word in _LITE_WORDS):
        return "lite"
    if str(task_type or "") == "code_change" and 0 < len(text) <= 36:
        return "lite"
    return "medium"


def _independent_heavy_words(goal: str) -> list[str]:
    """收集命中的重型词，去掉互为子串的短词，只保留最长独立词。"""
    text = str(goal or "").lower()
    hits = list(dict.fromkeys(w for w in _HEAVY_WORDS if w in text))
    kept = []
    for word in hits:
        if any(other != word and word in other for other in hits):
            continue
        kept.append(word)
    return kept


def needs_root_recon(goal, delivery=None, *, depth_tier="",
                     explicit_deliverables=None,
                     success_metrics=None) -> bool:
    """Heavy 且目标开放/足够长/含多个独立重型词时，先做根级勘探再锁合同。"""
    if str(depth_tier or "") != "heavy":
        return False
    open_ended = isinstance(delivery, dict) and delivery.get("open_ended") is True
    explicit = (explicit_deliverables if explicit_deliverables is not None
                else _explicit_deliverables(goal))
    if explicit:
        return False
    reqs = delivery.get("requirements") if isinstance(delivery, dict) else None
    if isinstance(reqs, list) and _requirement_rows(reqs):
        return False
    metrics = (success_metrics if success_metrics is not None
               else _extract_block_items(goal, _METRIC_BLOCK_KEYS))
    if metrics and not open_ended:
        return False
    if open_ended:
        return True
    compact = "".join(str(goal or "").split())
    if len(compact) >= 80:
        return True
    return len(_independent_heavy_words(goal)) >= 2


def extract_constraints(goal: str) -> list[str]:
    """从目标原文提取用户明确写出的约束句（不臆造、不改写）。"""
    out: list[str] = []
    for sentence in _CLAUSE_SPLIT.split(str(goal or "")):
        sentence = _clean(sentence)
        if not sentence:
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
        if text not in out:
            out.append(text)
        if len(out) >= _MAX_CONSTRAINTS:
            break
    return out


_DELIVERY_META_KEYS = {"intake_cutover", "source_epic", "milestone",
                       "project", "open_ended", "source_policy"}


def _goal_blocks(goal: str) -> list[tuple[str, str]]:
    """抽取【标题】分区及正文（到下一个【】或文末）；确定性、不改写。"""
    text = str(goal or "")
    marks = list(_SECTION_RE.finditer(text))
    out: list[tuple[str, str]] = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        body = text[m.end():end].strip().strip("：:").strip()
        out.append((m.group(1).strip(), body))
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


def _explicit_deliverables(goal: str) -> list[dict]:
    """从【交付物…】分区抽取用户显式交付物；未声明返回空（走类型模板）。"""
    rows: list[dict] = []
    for title, body in _goal_blocks(goal):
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


_INTERNAL_RESTRICT_WORDS = (
    "仅限仓内", "仅仓内", "只用仓内", "仅使用仓内", "离线", "纯重构",
    "禁止外部", "不使用外部", "不访问外部", "internal_only",
)


def _source_policy(goal: str, delivery, kind: str = "") -> str:
    """显式交付策略优先；工具构建/调研默认允许外部来源，显式限定仓内/离线/纯重构除外。"""
    raw = delivery.get("source_policy") if isinstance(delivery, dict) else None
    if isinstance(raw, str) and raw in {"internal_only", "external_allowed"}:
        return raw
    text = str(goal or "").lower()
    if "external_allowed" in text:
        return "external_allowed"
    if any(word in text for word in _INTERNAL_RESTRICT_WORDS):
        return "internal_only"
    if str(kind or "") in {"build_tool", "research"}:
        return "external_allowed"
    return "internal_only"


def build_brief(goal: str, *, delivery=None, task_type: str = "",
                now: str = "") -> dict:
    """确定性构建任务书（不调用模型、不读文件）。"""
    raw = str(goal or "").strip()
    kind = task_type if task_type in TASK_TYPES else detect_task_type(raw)
    source_policy = _source_policy(raw, delivery, kind)
    constraints = extract_constraints(raw)
    if not constraints:
        constraints = list(_DEFAULT_CONSTRAINTS)
    required_constraints = [
        "子单元 acceptance 是全部验收门槛；不得自加抽象或越出分配 write_set。",
        ("source_policy=internal_only：优先复用 reuse-search.py 与 global_index；"
         "不得默认访问外部来源。" if source_policy == "internal_only" else
         "source_policy=external_allowed：允许外部来源，需记录可核对来源。"),
    ]
    for constraint in required_constraints:
        if constraint not in constraints:
            constraints.append(constraint)
    explicit = _explicit_deliverables(raw)
    deliverables = explicit or [dict(x) for x in _TYPE_DELIVERABLES.get(
        kind, _TYPE_DELIVERABLES["general"])]
    deliverables = _merge_delivery(deliverables, delivery)
    rubric = [dict(x) for x in _COMMON_RUBRIC] + [
        dict(x) for x in _TYPE_RUBRIC.get(kind, [])]
    clarifications = [dict(x) for x in _DEFAULT_CLARIFICATIONS]
    if isinstance(delivery, dict) and delivery.get("open_ended"):
        clarifications.append({
            "question": "开放性目标如何判定真正达成？",
            "default_assumption": "以可观察现实结果与独立验收证据为准，不以文件存在为准",
            "blocking": False,
        })
    success_metrics = _extract_block_items(raw, _METRIC_BLOCK_KEYS)
    decision_priority = _extract_block_items(raw, _PRIORITY_BLOCK_KEYS)
    if not decision_priority:
        decision_priority = list(_DEFAULT_DECISION_PRIORITY)
    external_rows = _merge_delivery([], delivery)
    depth_tier = derive_depth_tier(raw, task_type=kind,
                                   deliverables=explicit + external_rows)
    contract_state = (
        "provisional" if needs_root_recon(
            raw, delivery=delivery, depth_tier=depth_tier,
            explicit_deliverables=explicit,
            success_metrics=success_metrics) else "committed")
    created = now or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return {
        "schema": BRIEF_SCHEMA,
        "title": _title(raw) or "未命名目标",
        "objective": raw,
        "task_type": kind,
        "depth_tier": depth_tier,
        "contract_state": contract_state,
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
        "success_metrics": success_metrics,
        "decision_priority": decision_priority,
        "source_policy": source_policy,
        "source": "deterministic+delivery" if (
            isinstance(delivery, dict) and delivery) else "deterministic",
        "created_at": created,
    }


def _recon_deliverable_rows(items) -> list[dict]:
    """把勘探发现的交付细化项规范成带 id/name/acceptance 的交付物行。"""
    out: list[dict] = []
    for item in items or []:
        if isinstance(item, dict):
            text = (_clean(item.get("description")) or _clean(item.get("text"))
                    or _clean(item.get("name")))
            if not text:
                continue
            rid = _clean(item.get("id")) or f"r{len(out) + 1}"
            name = _clean(item.get("name")) or _deliverable_name(
                text, len(out) + 1)
            acc = (_clean(item.get("acceptance")) or _clean(item.get("verify"))
                   or "满足本项描述的全部明确要求，并提供可复核证据")
        else:
            text = _clean(item)
            if not text:
                continue
            rid = f"r{len(out) + 1}"
            name = _deliverable_name(text, len(out) + 1)
            acc = "满足本项描述的全部明确要求，并提供可复核证据"
        out.append({"id": rid, "name": name[:80], "required": True,
                    "description": text[:_MAX_DELIVERABLE_TEXT],
                    "acceptance": acc, "source": "recon"})
    return out


def _string_items(items) -> list[str]:
    """把字符串或 dict 列表归一化成去重后的非空字符串列表。"""
    out: list[str] = []
    for item in items or []:
        if isinstance(item, dict):
            text = (_clean(item.get("text")) or _clean(item.get("metric"))
                    or _clean(item.get("criterion"))
                    or _clean(item.get("name")))
        else:
            text = _clean(item)
        if text and text not in out:
            out.append(text)
    return out


def commit_recon_brief(provisional_brief: dict, recon_findings: dict,
                       *, now: str = "") -> dict:
    """把根级勘探发现合并进临时任务书并固化为 committed 正式合同。"""
    if not isinstance(provisional_brief, dict) or not provisional_brief:
        raise ValueError("provisional_brief.invalid")
    findings = recon_findings if isinstance(recon_findings, dict) else {}
    out = dict(provisional_brief)
    out["objective"] = str(provisional_brief.get("objective") or "")
    out["contract_state"] = "committed"
    base = [dict(d) for d in (out.get("deliverables") or [])
            if isinstance(d, dict)]
    kept = [d for d in base if d.get("source") == "user_goal"
            or d.get("external")
            or str(d.get("id") or "").startswith("ext:")]
    raw_deliverables = (findings.get("deliverables")
                        if findings.get("deliverables") is not None
                        else findings.get("requirements"))
    seen = {str(d.get("id") or "") for d in kept}
    for row in _recon_deliverable_rows(raw_deliverables):
        if str(row.get("id") or "") in seen:
            row["id"] = f"recon-{len(kept) + 1}"
        if row["id"] in seen:
            continue
        seen.add(row["id"])
        kept.append(row)
    out["deliverables"] = kept or base
    constraints = [str(x) for x in (out.get("constraints") or [])
                   if str(x).strip()]
    extra_constraints = (findings.get("constraints")
                         if findings.get("constraints") is not None
                         else findings.get("additional_constraints"))
    for text in _string_items(extra_constraints):
        if text not in constraints:
            constraints.append(text)
    out["constraints"] = constraints
    metrics = [str(x) for x in (out.get("success_metrics") or [])
               if str(x).strip()]
    raw_metrics = (findings.get("success_metrics")
                   if findings.get("success_metrics") is not None
                   else findings.get("acceptance_criteria")
                   or findings.get("metrics"))
    for text in _string_items(raw_metrics):
        if text not in metrics:
            metrics.append(text)
    out["success_metrics"] = metrics
    out["created_at"] = (now or _clean(out.get("created_at"))
                         or datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    if findings:
        src = _clean(out.get("source")) or "deterministic"
        if "recon" not in src:
            out["source"] = f"{src}+recon"
    problems = validate_brief(out)
    if problems:
        raise ValueError(f"committed brief invalid: {'; '.join(problems[:6])}")
    return out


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
    if brief.get("source_policy", "internal_only") not in {
            "internal_only", "external_allowed"}:
        bad.append("source_policy.invalid")
    if "depth_tier" in brief and brief.get("depth_tier") not in DEPTH_TIERS:
        bad.append("depth_tier.invalid")
    if ("contract_state" in brief
            and brief.get("contract_state") not in CONTRACT_STATES):
        bad.append("contract_state.invalid")
    bad.extend(_deliverable_problems(brief.get("deliverables")))
    bad.extend(_rubric_problems(brief.get("quality_rubric")))
    dod = brief.get("definition_of_done")
    if not isinstance(dod, list) or not dod:
        bad.append("definition_of_done.empty")
    bad.extend(_list_field_problems(
        brief, ("constraints", "non_goals", "assumptions", "clarifications")))
    for key in ("success_metrics", "decision_priority"):
        val = brief.get(key, [])
        if not isinstance(val, list):
            bad.append(f"{key}.not_list")
        elif any(not _clean(x) for x in val):
            bad.append(f"{key}.item_empty")
    return bad


def brief_summary(brief) -> dict:
    """紧凑摘要（控制台/事件/交付 manifest 用）。"""
    if not isinstance(brief, dict) or not brief:
        return {}
    return {
        "title": _clean(brief.get("title"))[:120],
        "task_type": _clean(brief.get("task_type")),
        "depth_tier": _clean(brief.get("depth_tier") or "medium"),
        "contract_state": _clean(brief.get("contract_state") or "committed"),
        "source_policy": _clean(brief.get("source_policy") or "internal_only"),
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
        "success_metric_count": len(brief.get("success_metrics") or []),
        "decision_priority": [
            _clean(x)[:100] for x in (brief.get("decision_priority") or [])
            if _clean(x)
        ][:6],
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
    state = _clean(b.get("contract_state") or "committed")
    if state not in CONTRACT_STATES:
        state = "committed"
    lines = [
        f"# 任务书 · {_clean(b.get('title')) or '未命名目标'}",
        "",
        f"> 合同状态：`{state}` ｜ "
        f"类型：`{_clean(b.get('task_type')) or 'general'}` ｜ "
        f"深度档：`{_clean(b.get('depth_tier') or 'medium')}` ｜ "
        f"来源策略：`{_clean(b.get('source_policy') or 'internal_only')}` ｜ "
        f"来源：{_clean(b.get('source')) or 'deterministic'} ｜ "
        f"生成：{_clean(b.get('created_at'))}",
        "",
    ]
    if state == "provisional":
        lines += ["> 临时任务书：根级勘探后固化为正式合同，生成式判据暂缓承诺。", ""]
    lines += [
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
    lines += _md_bullet_section("非目标", b.get("non_goals"), "- （无）")
    lines += _md_bullet_section(
        "默认假设（无法实时确认时按此推进）", b.get("assumptions"),
        "- （无）")
    lines += _md_clarifications(b)
    lines += _md_rubric(b)
    lines += _md_bullet_section(
        "成功指标（量化验收阈值）", b.get("success_metrics"),
        "- （未显式给出；见待澄清问题，按质量评分标准与验收证据判定）")
    lines += _md_bullet_section(
        "决策优先级（冲突时先保谁）", b.get("decision_priority"),
        "- （无）")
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
    return ("交付物（逐条对齐）", "\n".join(rows), 40)


def _prompt_list_section(brief: dict, key: str, label: str, weight: int):
    """约束/非目标/假设/DoD 这类字符串列表节；过滤空白后为空则 None。"""
    rows = [str(x) for x in (brief.get(key) or []) if str(x).strip()]
    if not rows:
        return None
    return (label, "；".join(_clean(x) for x in rows[:8]), weight)


def _prompt_rubric_section(brief: dict):
    """质量评分节（最多 8 条）；无有效行返回 None。"""
    rubric = [r for r in (brief.get("quality_rubric") or [])
              if isinstance(r, dict)]
    if not rubric:
        return None
    return ("质量评分标准", "；".join(
        f"{_clean(r.get('label')) or _clean(r.get('dimension'))}="
        f"{_clean(r.get('bar'))}" for r in rubric[:8]), 20)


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
    """按权重分配预算并逐节截断；每节保底可见，不再整节省略。

    旧分配用固定比例 ``room * weight / total``，长 objective 挤占后
    质量评分标准/DoD 会因预算 <160 被整节丢进省略清单——真实 F1 材料里
    「质量评分标准」正是这样消失的，终审无法按 rubric 判质量。
    现改为：先给每节保底前缀，短节用不完的预算按权重迭代补给长节，
    任何一节都不会静默消失（超长只在本节内截断并留标记）。
    """
    if not sections:
        return []
    n = len(sections)
    texts = [f"{label}：{body}" for label, body, _ in sections]
    room = max(n * 12, int(room))
    floor = max(24, min(180, room // n))
    alloc = [0] * n
    remaining = room
    for i, text in enumerate(texts):
        take = min(len(text), floor, remaining)
        alloc[i] = take
        remaining -= take
    # 短节没用完的预算不浪费：按权重迭代补给仍被截断的长节。
    while remaining > 0:
        needy = [i for i in range(n) if alloc[i] < len(texts[i])]
        if not needy:
            break
        total_w = sum(sections[i][2] for i in needy) or 1
        progressed = 0
        for i in needy:
            if remaining <= 0:
                break
            share = max(1, remaining * sections[i][2] // total_w)
            take = min(share, len(texts[i]) - alloc[i], remaining)
            alloc[i] += take
            remaining -= take
            progressed += take
        if progressed == 0:
            break
    marker = "…[本节截断，完整见 BRIEF.md]"
    parts: list[str] = []
    for i, text in enumerate(texts):
        if alloc[i] >= len(text):
            parts.append(text)
        elif alloc[i] >= len(marker) + 12:
            parts.append(text[: alloc[i] - len(marker)] + marker)
        else:
            parts.append(text[: max(8, alloc[i])] + "…")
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
    for key, label, weight in (
            ("constraints", "约束", 10), ("non_goals", "不做范围", 10),
            ("assumptions", "默认假设", 10),
            ("success_metrics", "成功指标", 10),
            ("decision_priority", "决策优先级", 9),
            ("definition_of_done", "完成定义 DoD", 14)):
        section = _prompt_list_section(brief, key, label, weight)
        if section is not None:
            sections.append(section)
    rubric_section = _prompt_rubric_section(brief)
    if rubric_section is not None:
        sections.append(rubric_section)
    clar_section = _prompt_clarifications_section(brief)
    if clar_section is not None:
        sections.append(clar_section)
    state = _clean(brief.get("contract_state") or "committed")
    if state not in CONTRACT_STATES:
        state = "committed"
    state_note = "（临时合同：待根级勘探后固化）" if state == "provisional" else ""
    header = (f"任务类型：{_clean(brief.get('task_type'))} ｜ "
              f"深度档：{_clean(brief.get('depth_tier') or 'medium')} ｜ "
              f"合同状态：{state}{state_note}")
    # objective 最多占 30% 预算，长目标截断留标记，合同节不陪葬。
    obj_budget = max(160, limit * 3 // 10)
    if len(objective) > obj_budget:
        objective = objective[:obj_budget] + "…[objective 截断，完整见 BRIEF.md]"
    head = f"任务书 objective：{objective}\n{header}"
    policy = _clean(brief.get("source_policy") or "internal_only")
    policy_text = (
        "优先复用 reuse-search.py 与 global_index，不默认访问外部来源。"
        if policy == "internal_only" else
        "允许外部来源，关键结论必须记录可核对来源。")
    sections.append(("来源策略", f"{policy}：{policy_text}", 8))
    room = limit - len(head) - 20  # 换行/兜底余量（每节已保底可见，无省略清单）
    parts = [head] + _fit_prompt_sections(sections, room)
    text = "\n".join(parts)
    if len(text) > limit:  # 兜底：仍超限只切尾部并留标记
        text = text[:limit - 24] + "\n…（完整任务书见 BRIEF.md）"
    return text
