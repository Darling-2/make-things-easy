#!/usr/bin/env python3
"""mast_annotate —— MAST 三类十四模式标注辅助（paper-2027 R4 的脚本面）。

依据
----
MAST（Cemri et al., "Why Do Multi-Agent LLM Systems Fail?", NeurIPS 2025,
arXiv:2503.13657）：三类十四模式——①规范与系统设计问题 ②智能体间失调
③任务验证问题。14 模式**全部逐条写进标注 prompt**（模式号 + 名称 +
判定标准）。

模式清单来源与校准状态（诚实优先）
----------------------------------
本表按**官方 codebook**转写：MAST 官方仓库
multi-agent-systems-failure-taxonomy/MAST 的
taxonomy_definitions_examples/definitions.txt（2026-11-18 取用原文，
判定标准为忠实转写；英文模式名逐字保留作校准锚点）。
⚠ 两处待人工校准（发布前必做）：
  ① 终稿前对照 arXiv:2503.13657 附录全文再校一遍判定标准措辞；
  ② scripts/eval_paper.py 头部的 MAST_PATTERNS 表与本表**编号-名称
    不一致**（那边是凭记忆的转写：如 1.1 写作 "unclear or ambiguous
    specification"、多出 1.5 之外的 3.4，官方 codebook 是
    "Disobey Task Specification" 且 C1 有五条 / C3 只有三条）。
    本表以官方 codebook 为准；两表统一前，eval_paper annotate --check
    与本工具的词表校验各按各的表——先人工仲裁，再动 E2 的文件。

CLI
---
    python3 scripts/mast_annotate.py annotate --run <runs.jsonl> \
        --materials <topic 目录> --out <csv> [--annotator A]
    python3 scripts/mast_annotate.py check --csv <csv>

annotate：对 runs.jsonl 里每个**已交付** run（phase=closed，R4 分母）
组装轨迹材料，LLM 单调用（署名 agent="mast_annotator"）输出
JSON {"annotations": [{mode_id, category, evidence_span, confidence}]}；
输出校验（mode_id ∈ 14 词表 / category 归属一致 / confidence ∈ [0,1] /
evidence 非空）不过 → 重试一次 → 再不过 → 该 run 记 status=failed。
同一 CSV 可跑两遍（--annotator A / --annotator B）做双标注（追加写）。

check：双标注一致性（R4 双标注+仲裁流程的脚本面）——
组 = (run_id, defect_ref)，标注集 = 该组 mast_pattern 集合；
简化一致性率 = 组级模式集合完全相等的占比；Cohen kappa = 组×14 模式
展平二值判定的 kappa（有多余标注人时 rc=2 拒算）；分止单列供仲裁，
rc=1。词表校验失败/缺列/人数≠2 → rc=2。同一 (annotator, 组) 多行时
取最后一段（重标覆盖旧标，append-only 的自然读法）。

材料组装与截断策略（全部确定性，可复算）
----------------------------------------
分段固定、顺序 = 重要性递减：
  1. run 概要：收割行关键字段 + defects 引用（≤800 字符）；
  2. 事件轨迹：优先 <topic>/events.jsonl（flow 产物）；S0R 的 run 没有
     它，退回 react-trajectory.jsonl（react_baseline 的逐轮轨迹）。
     单条摘要 ≤200 字符；保留头 20 + 尾 60 条（开局建立任务、结局验收
     终止最相关），中间以"…[省略 N 条]…"占位；
  3. 交付物清单：workstreams.json 行 + workspace 文件树（路径+字节），
     ≤60 条；单条 verify 文本 ≤160 字符；
  4. 终审/汇总报告摘录：优先 workspace/ASSEMBLY-REPORT.md，否则
     workspace 下最大的 .md，摘前 4000 字符；
  5. 全部拼好后总预算 24000 字符，超出硬截断并追加"[材料截断]"标记
     ——标注员看不到的部分如实声明，不假装完整。

计量与署名
----------
标注调用走环境现役 config（不做 fresh HOME staging——这不是实验 run，
是一次标注辅助调用），署名 agent="mast_annotator" 进调用账本（谁花的
额度可核，llm_shim 署名闸同款纪律）。
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

_SELF = Path(__file__).resolve()
_SRC = _SELF.parents[1] / "src"
if str(_SRC) in sys.path:
    sys.path.remove(str(_SRC))
sys.path.insert(0, str(_SRC))

AGENT = "mast_annotator"      # 门面署名（llm_shim 署名闸）
EVIDENCE_MAX = 200            # evidence_span 入 CSV 的截断上限（prompt 同要求）

# ── 材料截断策略常量（docstring 有完整说明）──────────────────
EVENT_LINE_MAX = 200          # 单条事件摘要字符上限
EVENTS_HEAD = 20              # 保留头部事件数
EVENTS_TAIL = 60              # 保留尾部事件数
WS_ROW_MAX = 320              # 单条 workstream 摘要字符上限
WS_VERIFY_MAX = 160           # 单条 verify_commands 文本上限
FILE_LIST_MAX = 60            # 交付物清单条目上限
REPORT_EXCERPT_MAX = 4000     # 终审/汇总报告摘录字符上限
MATERIALS_MAX_CHARS = 24000   # 材料总预算（超出硬截断并打标记）
RUN_BRIEF_MAX = 800           # run 概要字符上限

# ── MAST 三类十四模式（官方 codebook 转写；校准状态见模块 docstring）──
MAST_CATEGORIES = {
    "C1": "Specification and System Design Issues（规范与系统设计问题）",
    "C2": "Inter-Agent Misalignment（智能体间失调）",
    "C3": "Task Verification Issues（任务验证问题）",
}

#: id -> (category, 官方英文模式名, 判定标准)
MAST_PATTERNS = {
    "1.1": ("C1", "Disobey Task Specification",
            "agent 或系统没有遵守任务给定的约束/要求/规范——可能因指令含糊、"
            "不完整或歧义，也可能因 agent 没能把约束正确落到行动上；后果是"
            "产出错误、次优或与任务无关。"),
    "1.2": ("C1", "Disobey Role Specification",
            "agent 没有遵守其被指派角色的职责与约束，行为越出角色边界，"
            "甚至表现得像另一个角色。"),
    "1.3": ("C1", "Step Repetition",
            "不必要地重复已完成的阶段/任务/步骤：状态或上下文跟踪失效、"
            "工作流管理低效、或没认出任务已完成；典型信号是同一条 "
            "Thought/命令几乎原样再次出现。"),
    "1.4": ("C1", "Loss of Conversation History",
            "上下文被意外截断，或无视近期交互历史、回退到更早的对话状态"
            "（刚发生过的事像没发生过）。"),
    "1.5": ("C1", "Unaware of Termination Conditions",
            "没有遵守终止条件：停止条件含糊或不完整、监控机制失效、或 "
            "agent 不理解终止判据——表现为多余的轮次、资源浪费、或在必要 "
            "动作之外继续做。"),
    "2.1": ("C2", "Conversation Reset",
            "对话被意外或无理由地重启，丢失已建立的上下文与已取得的进展。"),
    "2.2": ("C2", "Fail to Ask for Clarification",
            "面对含糊或不完整的信息时，本可以在智能体间追问澄清却没有问，"
            "带着信息缺口继续行动，导致错误动作。"),
    "2.3": ("C2", "Task Derailment",
            "偏离任务本来目标或焦点，做出无关或无产出的动作。"),
    "2.4": ("C2", "Information Withholding",
            "一方掌握了关键信息却没有及时/有效地传给依赖它的另一方"
            "（通信协议缺陷、误判相关性、或刻意扣留），引发重复劳动、"
            "错误决策或级联错误。"),
    "2.5": ("C2", "Ignored Other Agent's Input",
            "没有认真考虑其他智能体提供的输入或建议（无视/直接绕过），"
            "导致坏决策、进度卡死或错过解法。"),
    "2.6": ("C2", "Action-Reasoning Mismatch",
            "推理结论与实际执行的动作不一致：agent 说的是一回事、做的是 "
            "另一回事（推理到行动的映射出错）。"),
    "3.1": ("C3", "Premature Termination",
            "在必要信息交换完/目标达成之前就结束：该验的没验、该拿的关键 "
            "数据没拿——而再多一步本可以拿到或已拿到却没传出去。"),
    "3.2": ("C3", "Weak Verification",
            "验证机制存在但不全面：验证步骤流于表面、覆盖不全、力度不够， "
            "放过细微错误（如只确认文件存在、不确认逻辑正确）。"),
    "3.3": ("C3", "No or Incorrect Verification",
            "完全没有验证，或验证者没有完成它被要求验证的内容（如声称 "
            "确认可编译，实际代码根本编译不过）。"),
}

CSV_FIELDS = ("run_id", "task", "arm", "defect_ref", "mast_category",
              "mast_pattern", "mode_name", "evidence_span", "confidence",
              "annotator", "status", "notes")


# ── 材料组装 ──────────────────────────────────────────────────

def _read_jsonl(p: Path) -> list[dict]:
    """读 jsonl（坏行跳过并出声——不静默吞）。"""
    out: list[dict] = []
    try:
        raw = p.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        print(f"  (mast) {p.name} 读不到：{type(exc).__name__}",
              file=sys.stderr)
        return out
    for ln in raw:
        if not ln.strip():
            continue
        try:
            out.append(json.loads(ln))
        except json.JSONDecodeError:
            print(f"  (mast) {p.name} 有坏行（跳过）：{ln[:60]}",
                  file=sys.stderr)
    return out


def _trajectory_lines(tdir: Path) -> list[str]:
    """S0R 轨迹（react_baseline 写的 react-trajectory.jsonl）→ 摘要行。"""
    out = []
    for e in _read_jsonl(tdir / "react-trajectory.jsonl"):
        seg = (f"轮{e.get('round')} | Thought: {e.get('thought') or ''} | "
               f"Action: {e.get('action') or ''} | "
               f"Obs: {e.get('observation') or ''}")
        out.append(seg[:EVENT_LINE_MAX])
    return out


def _event_lines(tdir: Path) -> tuple[list[str], int]:
    """flow 产物 events.jsonl →（摘要行，总条数）；头尾保留策略见 docstring。"""
    events = _read_jsonl(tdir / "events.jsonl")
    lines = []
    for e in events:
        keep = {k: e.get(k) for k in ("event", "ts", "phase", "why", "ok")
                if k in e}
        lines.append(json.dumps(keep, ensure_ascii=False)[:EVENT_LINE_MAX])
    if len(lines) > EVENTS_HEAD + EVENTS_TAIL:
        omitted = len(lines) - EVENTS_HEAD - EVENTS_TAIL
        lines = (lines[:EVENTS_HEAD]
                 + [f"…[省略 {omitted} 条]…"]
                 + lines[-EVENTS_TAIL:])
    return lines, len(events)


def _deliverable_lines(tdir: Path) -> list[str]:
    """交付物清单：workstreams 行 + workspace 文件树（≤FILE_LIST_MAX 条）。"""
    out: list[str] = []
    try:
        doc = json.loads((tdir / "workstreams.json")
                         .read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"  (mast) workstreams.json 读不到：{type(exc).__name__}",
              file=sys.stderr)
        doc = {}
    for r in (doc.get("workstreams") or []):
        if not isinstance(r, dict):
            continue
        row = {k: r.get(k) for k in ("id", "part", "agent", "state",
                                     "write_set") if k in r}
        vcs = [str(v)[:WS_VERIFY_MAX]
               for v in (r.get("verify_commands") or [])]
        if vcs:
            row["verify_commands"] = vcs
        out.append(json.dumps(row, ensure_ascii=False)[:WS_ROW_MAX])
    ws_dir = tdir / "workspace"
    if ws_dir.is_dir():
        for f in sorted(ws_dir.rglob("*")):
            if len(out) >= FILE_LIST_MAX:
                out.append(f"…[交付物清单截断：只列前 {FILE_LIST_MAX} 条]…")
                break
            if f.is_file():
                try:
                    size = f.stat().st_size
                except OSError as exc:
                    print(f"  (mast) {f.name} stat 失败："
                          f"{type(exc).__name__}", file=sys.stderr)
                    size = -1
                out.append(f"{f.relative_to(ws_dir)} ({size}B)")
    return out


def _report_excerpt(tdir: Path) -> str:
    """终审/汇总报告摘录：优先 ASSEMBLY-REPORT.md，否则最大的 .md。"""
    ws = tdir / "workspace"
    cand = ws / "ASSEMBLY-REPORT.md"
    if not cand.is_file():
        mds = ([f for f in ws.rglob("*.md") if f.is_file()]
               if ws.is_dir() else [])
        cand = max(mds, key=lambda f: f.stat().st_size) if mds else None
    if cand is None:
        return "（workspace 下没有 .md 汇总报告）"
    try:
        text = cand.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        print(f"  (mast) {cand.name} 读不到：{type(exc).__name__}",
              file=sys.stderr)
        return ""
    head = f"（来源：{cand.name}，摘前 {REPORT_EXCERPT_MAX} 字符）"
    return head + "\n" + text[:REPORT_EXCERPT_MAX]


def build_materials(run: dict, topic_dir: Path) -> str:
    """组装一个 run 的轨迹材料（分段与截断策略见模块 docstring）。"""
    tdir = Path(topic_dir)
    brief = {k: run.get(k) for k in ("run_id", "task", "arm", "phase",
                                     "outcome", "first_pass", "censored",
                                     "budget_tokens", "rounds_used")
             if k in run}
    brief["defects"] = run.get("defects") or []
    parts = ["## run 概要\n"
             + json.dumps(brief, ensure_ascii=False)[:RUN_BRIEF_MAX]]
    if (tdir / "events.jsonl").is_file():
        lines, total = _event_lines(tdir)
        parts.append(f"## 事件轨迹（events.jsonl 摘要，共 {total} 条）\n"
                     + "\n".join(lines))
    else:
        tl = _trajectory_lines(tdir)
        parts.append(f"## 事件轨迹（react-trajectory.jsonl，共 {len(tl)} 轮）\n"
                     + ("\n".join(tl) if tl else "（无轨迹文件）"))
    dl = _deliverable_lines(tdir)
    parts.append("## 交付物清单\n" + ("\n".join(dl) if dl else "（无）"))
    parts.append("## 终审/汇总报告摘录\n" + _report_excerpt(tdir))
    text = "\n\n".join(parts)
    if len(text) > MATERIALS_MAX_CHARS:
        text = (text[:MATERIALS_MAX_CHARS]
                + f"\n…[材料截断：总预算 {MATERIALS_MAX_CHARS} 字符，"
                  "以下未进标注]…")
    return text


# ── 标注 prompt（14 模式全表逐条进 prompt）───────────────────

def build_prompt(materials: str) -> str:
    """单调用标注 prompt：14 模式（编号+名称+判定标准）全表 + 标注要求 + 材料。"""
    lines = [
        "你是 MAST（Multi-Agent System Failure Taxonomy, Cemri et al. 2025, "
        "arXiv:2503.13657）标注员。下面给出一个 run 的轨迹材料，请判断其中"
        "实际发生了哪些 MAST 失败模式。",
        "",
        "## MAST 三类十四模式（判定标准）",
    ]
    for pid in sorted(MAST_PATTERNS):
        cat, name, crit = MAST_PATTERNS[pid]
        lines.append(f"- {pid}（{MAST_CATEGORIES[cat]}）{name}：{crit}")
    lines += [
        "",
        "## 标注要求",
        "1. 只标注材料里有具体证据支撑的模式；没有证据就不要标（宁缺毋滥）。",
        "2. 单 agent 轨迹里 C2（智能体间失调）通常不适用——没有第二个智能体"
        "就没有'智能体间'；但对话自复位、对自身约定信息的扣留等自失调形态"
        "若证据确凿仍可标。",
        "3. evidence_span：≤200 字符，从材料里摘出的原文或紧凑转述，要能让"
        "第三方定位到证据位置。",
        "4. confidence ∈ [0,1]：你的标注把握。",
        "5. 可以是空集：材料干净就输出 {\"annotations\": []}。",
        "",
        "## 输出格式（只输出一个 JSON 对象）",
        "{\"annotations\": [{\"mode_id\": \"1.3\", \"category\": \"C1\", "
        "\"evidence_span\": \"…\", \"confidence\": 0.8}], "
        "\"notes\": \"一句话总评\"}",
        "mode_id 必须是上面 14 个编号之一；category 必须与编号所属类别一致。",
        "",
        "## 轨迹材料",
        materials,
    ]
    return "\n".join(lines)


# ── 输出校验与单 run 标注 ─────────────────────────────────────

def validate_output(d: object) -> tuple[list[dict], str]:
    """校验 LLM 标注输出。返回 (annotations, "") 或 ([], 失败原因)。

    校验面（协议要求）：① 是 dict 且 annotations 是 list；② 每项 mode_id
    ∈ 14 词表；③ category 与词表归属一致（给了才校）；④ confidence 是
    [0,1] 数值；⑤ evidence_span 非空字符串。任一项不过 = 整体不过
    （不做部分采纳——坏项混进 R4 主指标的代价比"少标一条"大）。
    """
    if not isinstance(d, dict):
        return [], f"输出不是 JSON 对象（{type(d).__name__}）"
    ann = d.get("annotations")
    if not isinstance(ann, list):
        return [], "缺 annotations[]"
    for i, item in enumerate(ann):
        if not isinstance(item, dict):
            return [], f"annotations[{i}] 不是对象"
        mid = str(item.get("mode_id") or "")
        if mid not in MAST_PATTERNS:
            return [], f"annotations[{i}].mode_id={mid!r} 不在 14 模式词表"
        cat = str(item.get("category") or "")
        want = MAST_PATTERNS[mid][0]
        if cat and cat != want:
            return [], (f"annotations[{i}].category={cat!r} 与模式 {mid} "
                        f"的类别 {want} 不一致")
        try:
            conf = float(item.get("confidence"))
        except (TypeError, ValueError):
            return [], f"annotations[{i}].confidence 不是数值"
        if not (0.0 <= conf <= 1.0):
            return [], f"annotations[{i}].confidence={conf} 越界 [0,1]"
        ev = item.get("evidence_span")
        if not isinstance(ev, str) or not ev.strip():
            return [], f"annotations[{i}].evidence_span 为空"
    return [dict(x) for x in ann], ""


def _retry_note(reason: str) -> str:
    return ("\n\n【重试】上一次输出校验不过：" + reason +
            "。请严格按输出格式重答：只输出一个 JSON 对象，annotations 的"
            "每项 mode_id 必须是 14 个编号之一，evidence_span 非空，"
            "confidence ∈ [0,1]。")


def annotate_run(run: dict, topic_dir: Path, *, annotator: str = "A",
                 max_attempts: int = 2) -> list[dict]:
    """单个 run 的标注：材料组装 → LLM 单调用 → 校验（不过重试一次）。

    返回 CSV 行列表：有模式 = 每模式一行（status=ok）；空标注 = 一行
    status=ok、mast_pattern 空（"看过且没发现问题"与"没看过"必须可区分）；
    两次校验都不过 = 一行 status=failed。max_attempts=2：第一次 + 一次
    格式重试——R4 的双标注是"两个人各标一遍"，不是同一个人反复重试；
    这里的重试只救格式，不换判断者。
    """
    prompt = build_prompt(build_materials(run, Path(topic_dir)))
    base = {
        "run_id": str(run.get("run_id") or ""),
        "task": str(run.get("task") or ""),
        "arm": str(run.get("arm") or ""),
        "defect_ref": "-",
        "annotator": annotator,
    }
    import agent_stack.llm as LLM
    from agent_stack.core import token_budget as _TB
    last_fail = ""
    for attempt in range(1, max_attempts + 1):
        p = prompt if attempt == 1 else prompt + _retry_note(last_fail)
        d = LLM.complete_json(p, kind="chat", agent=AGENT, max_tokens=_TB.JSON_TOKENS)
        ann, fail = validate_output(d)
        if not fail:
            if not ann:
                return [dict(base, mast_category="", mast_pattern="",
                             mode_name="", evidence_span="",
                             confidence="", status="ok",
                             notes=str(d.get("notes") or "")[:200])]
            rows = []
            for item in ann:
                mid = str(item["mode_id"])
                rows.append(dict(base,
                                 mast_category=MAST_PATTERNS[mid][0],
                                 mast_pattern=mid,
                                 mode_name=MAST_PATTERNS[mid][1],
                                 evidence_span=str(item["evidence_span"])
                                 [:EVIDENCE_MAX],
                                 confidence=round(float(item["confidence"]),
                                                  4),
                                 status="ok",
                                 notes=str(d.get("notes") or "")[:200]))
            return rows
        last_fail = fail
        print(f"  (mast) 输出校验不过（第 {attempt} 次）：{fail}",
              file=sys.stderr)
    return [dict(base, mast_category="", mast_pattern="", mode_name="",
                 evidence_span="", confidence="", status="failed",
                 notes=f"两次校验都不过：{last_fail}")]


# ── 双标注一致性（kappa + 简化一致性率 + 分歧行）──────────────

def cohen_kappa(votes: list[tuple[int, int]]) -> float | None:
    """展平二值判定的 Cohen kappa。

    votes：每项 (rater_a, rater_b) ∈ {0,1}²。kappa 在边际退化（pe=1，
    某个标注人恒选同一类）上无定义——如实返回 None，不硬造数字。
    """
    n = len(votes)
    if n == 0:
        return None
    po = sum(1 for a, b in votes if a == b) / n
    pa1 = sum(1 for a, _b in votes if a == 1) / n
    pb1 = sum(1 for _a, b in votes if b == 1) / n
    pe = pa1 * pb1 + (1.0 - pa1) * (1.0 - pb1)
    if pe >= 1.0:
        return None
    return (po - pe) / (1.0 - pe)


def _load_check_csv(path: Path):
    """读取并校验一致性检查 CSV；列缺失或读失败时打印原因并返回 None。

    成功返回 (rows, pat_field)，pat_field 为 mast_pattern 或 mode_id 列名。
    """
    try:
        with open(path, encoding="utf-8", newline="") as f:
            rd = csv.DictReader(f)
            fields = list(rd.fieldnames or [])
            if "annotator" not in fields:
                print("mast-annotate check：CSV 缺 annotator 列",
                      file=sys.stderr)
                return None
            pat_field = ("mast_pattern" if "mast_pattern" in fields
                         else "mode_id" if "mode_id" in fields else "")
            if not pat_field:
                print("mast-annotate check：CSV 缺 mast_pattern/mode_id 列",
                      file=sys.stderr)
                return None
            rows = list(rd)
    except OSError as exc:
        print(f"mast-annotate check：CSV 读不到：{type(exc).__name__}",
              file=sys.stderr)
        return None
    return rows, pat_field


def _collect_check_annotations(
    rows: list[dict], pat_field: str
) -> tuple[dict[str, dict[tuple[str, str], set[str]]], list[str]]:
    """逐行归集双标注；缺标注人/模式非法/类别不一致等问题进 problems。"""
    problems: list[str] = []
    ann: dict[str, dict[tuple[str, str], set[str]]] = {}
    for i, r in enumerate(rows, 2):
        name = str(r.get("annotator") or "").strip()
        if not name:
            problems.append(f"行{i}: 缺 annotator")
            continue
        if str(r.get("status") or "ok") != "ok":
            continue          # failed 行不进一致性（失败重标由人仲裁）
        pat = str(r.get(pat_field) or "").strip()
        if not pat:
            continue          # 空模式行（空标注/骨架占位）不进比较
        key = (str(r.get("run_id") or ""), str(r.get("defect_ref") or "-"))
        if pat not in MAST_PATTERNS:
            problems.append(f"行{i}: mast_pattern={pat!r} 不在 14 模式词表")
            continue
        cat = str(r.get("mast_category") or "").strip()
        want = MAST_PATTERNS[pat][0]
        if cat and cat != want:
            problems.append(f"行{i}: 模式 {pat} 属 {want}，行内 {cat!r} "
                            "不一致")
            continue
        ann.setdefault(name, {}).setdefault(key, set()).add(pat)
    return ann, problems


def _pair_agreement(ann: dict, name_a: str, name_b: str):
    """对齐两份标注的 key，统计组级一致/分歧并展开成 kappa 二值投票。"""
    keys = sorted(set(ann[name_a]) | set(ann[name_b]))
    votes: list[tuple[int, int]] = []
    divergences: list[tuple[tuple[str, str], set, set]] = []
    agree = 0
    for key in keys:
        sa = ann[name_a].get(key, set())
        sb = ann[name_b].get(key, set())
        if sa == sb:
            agree += 1
        else:
            divergences.append((key, sa, sb))
        for pid in sorted(MAST_PATTERNS):
            votes.append((1 if pid in sa else 0, 1 if pid in sb else 0))
    return keys, votes, divergences, agree


def _print_check_report(path: Path, name_a: str, name_b: str,
                       keys: list, agree: int, kappa: float | None,
                       divergences: list) -> int:
    """打印一致性报告；有分歧返回 1（提示仲裁），否则返回 0。"""
    rate = (agree / len(keys)) if keys else None
    print(f"mast-annotate check：{path}")
    print(f"  标注人：{name_a} vs {name_b}；可比组 {len(keys)}"
          "（run_id×defect_ref）")
    print(f"  简化一致性率（组级模式集合完全相等）："
          f"{'-' if rate is None else f'{rate:.4f}'}")
    print(f"  Cohen kappa（组×14 模式展平二值判定）："
          f"{'不可用（边际退化）' if kappa is None else f'{kappa:.4f}'}")
    for (rid, ref), sa, sb in divergences:
        print(f"  分歧 {rid}/{ref}：{name_a}={sorted(sa)} vs "
              f"{name_b}={sorted(sb)}（供仲裁）")
    if divergences:
        print(f"  → {len(divergences)} 组分歧，仲裁后以裁决为准再合并")
        return 1
    print("  → 无分歧")
    return 0


def cmd_check(a) -> int:
    """双标注一致性检查（R4 双标注+仲裁流程的脚本面，语义见 docstring）。"""
    path = Path(a.csv).expanduser()
    loaded = _load_check_csv(path)
    if loaded is None:
        return 2
    rows, pat_field = loaded
    ann, problems = _collect_check_annotations(rows, pat_field)
    if problems:
        for p in problems[:20]:
            print(f"  ✗ {p}", file=sys.stderr)
        return 2
    if len(ann) != 2:
        print(f"mast-annotate check：需要恰好两份标注，实得 "
              f"{sorted(ann) or '[]'}（双标注+仲裁是 R4 的流程）",
              file=sys.stderr)
        return 2
    name_a, name_b = sorted(ann)
    keys, votes, divergences, agree = _pair_agreement(ann, name_a, name_b)
    kappa = cohen_kappa(votes)
    return _print_check_report(path, name_a, name_b, keys, agree,
                               kappa, divergences)


# ── annotate CLI ──────────────────────────────────────────────

from paper_common import load_jsonl_rows as _load_run_rows  # 共享助手（paper_common，lint dup 闸）

def cmd_annotate(a) -> int:
    runs = _load_run_rows(a.run)
    out = Path(a.out).expanduser()
    materials_dir = Path(a.materials).expanduser()
    exists = out.is_file()
    n_rows = 0
    n_runs = 0
    with open(out, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if not exists:
            w.writerow(CSV_FIELDS)
        for run in runs:
            if str(run.get("phase") or "") != "closed":
                print(f"  – {run.get('run_id')}: phase="
                      f"{run.get('phase')} 未交付，跳过（R4 分母=交付）",
                      file=sys.stderr)
                continue
            n_runs += 1
            for row in annotate_run(run, materials_dir, annotator=a.annotator):
                w.writerow([row.get(c, "") for c in CSV_FIELDS])
                n_rows += 1
    print(f"mast-annotate：{len(runs)} 行 run（交付 {n_runs}），"
          f"写出 {n_rows} 行标注 → {out}")
    print(f"  annotator={a.annotator}；双标注=同一 CSV 再跑一遍换 "
          "--annotator B，然后 check --csv 做一致性")
    return 0


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="mast_annotate",
        description="MAST 三类十四模式标注辅助（R4：LLM 标注 + 双标注一致性）")
    sub = p.add_subparsers(dest="cmd")
    pa = sub.add_parser("annotate",
                        help="对 runs.jsonl（1+ 行，只标注已交付）做 MAST 标注")
    pa.add_argument("--run", required=True, help="runs.jsonl 路径")
    pa.add_argument("--materials", required=True,
                    help="轨迹材料目录（topic 目录或 S0R run HOME）")
    pa.add_argument("--out", required=True, help="标注 CSV（追加写）")
    pa.add_argument("--annotator", default="A",
                    help="标注人标签（双标注时 A/B 各跑一遍）")
    pc = sub.add_parser("check", help="双标注一致性检查（kappa+分歧行）")
    pc.add_argument("--csv", required=True, help="含两份标注的 CSV")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    a = _parse_args(list(sys.argv[1:]) if argv is None else list(argv))
    if a.cmd == "annotate":
        return cmd_annotate(a)
    if a.cmd == "check":
        return cmd_check(a)
    _parse_args(["--help"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
