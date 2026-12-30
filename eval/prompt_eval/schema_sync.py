#!/usr/bin/env python3
"""schema_sync —— 四份 checker 输出 schema 副本的一致性闸。

背景：这套系统里 checker 的输出 schema 有**四份副本**：

  1. src/agent_stack/ops/checker.py::GATE_SCHEMA      （无工具判定，C1/C2/E1/C3/C4）
  2. src/agent_stack/agents/checker.py::prompt_body    （inspect 会话，final/复核）
  3. src/agent_stack/flow/final_review.py              （F1 终审会话）
  4. roles/checker.md                                  （人读文档，自称"口径必须一致"）

四份各写一遍，必然漂移：2026-12-29 调研时实测——
  · flow/final_review.py：defects 缺 severity/category/repro，顶层还缺
    route_to/evidence_coverage/complete/uncertainties；
  · agents/checker.py::prompt_body：顶层缺 complete/evidence_coverage/
    uncertainties，category 只列了 6 类（GATE_SCHEMA 是 10 类）；
  · roles/checker.md：顶层缺 complete/evidence_coverage/uncertainties，
    route_to 仍写着已退役角色 scribe。
漂移的后果不是报错，是**静默改语义**：severity 缺省按 blocker
（agents/checker.py::_as_defect），于是 nit 也拦交付。

这个脚本按源码文本判定，不 import 运行态，因此**在任何平台上都能跑**（在仓库根执行）：

    conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/schema_sync.py
    conda run -n make-things-easy python docs/research/prompt-eval-20261229/eval/schema_sync.py --self-test

退出码 0=一致，1=不一致。`--self-test` 用合成副本单独验证负向检测，
不依赖当前仓库是否已经漂移；随后仍会照常打印/判定当前仓库的一致性。
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

def _repo_root() -> Path:
    """向上找仓库根（有 pyproject.toml 的那一层）。

    写死 parents[N] 的话，同一份脚本换个目录（eval/prompt_eval/ 与
    docs/research/<方向>/eval/）就跑不起来——评测装置要能被复制到任何位置。
    """
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return here.parents[2]


ROOT = _repo_root()

COPIES = [
    ("ops/checker.py::GATE_SCHEMA",
     "src/agent_stack/ops/checker.py", '{"verdict":"accept|revise|abandon"'),
    ("agents/checker.py::prompt_body",
     "src/agent_stack/agents/checker.py", '{"verdict":"pass|reject"'),
    ("flow/final_review.py",
     "src/agent_stack/flow/final_review.py", '{"verdict":"pass|reject"'),
    ("roles/checker.md",
     "roles/checker.md", '{"verdict":"pass|reject"'),
]

#: 顶层必填键：以 ops/checker.py 的 GATE_SCHEMA 为准（9 键白名单，
#: 与 tests/unit/test_explorer_recall.py [R4] 的死字段闸同源）。
REQUIRED_TOP_KEYS = {
    "verdict", "route_to", "confidence", "evidence_coverage",
    "uncertainties", "reasons", "complete", "defects", "suggestions",
}

#: 缺陷内必填键。
REQUIRED_DEFECT_KEYS = {"where", "what", "fix", "severity", "category", "repro"}

#: 合法可派角色（与 ops/checker.py::_ROUTES 一致）。
ROLES = {"explorer", "executor", "planner", "assembler"}
RETIRED_ROLES = {"scribe"}

_ROLE_RUN = re.compile(r"[a-z][a-z0-9_]*(?:[|/、]\s*[a-z][a-z0-9_]*)+")


def _balanced_object(text: str, start: int) -> str:
    """从 text[start] 起的第一个括号配平的 {...}（跳过字符串字面量）。"""
    depth = 0
    in_str = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i + 1]
    return ""


def _scan_keys(obj_text: str, target_depth: int) -> set[str]:
    """取指定括号深度上的键名。

    值里常有 'accept|revise|abandon' 这种非 JSON 片段，json.loads 用不了；
    这里做的是**词法**扫描：跳过字符串字面量，按 { } [ ] 记深度，
    只有"字符串后面紧跟冒号"的才是键。
    """
    keys: set[str] = set()
    depth = 0
    i = 0
    n = len(obj_text)
    while i < n:
        ch = obj_text[i]
        if ch == '"':
            j = i + 1
            while j < n:
                if obj_text[j] == "\\":
                    j += 2
                    continue
                if obj_text[j] == '"':
                    break
                j += 1
            key = obj_text[i + 1:j]
            k = j + 1
            while k < n and obj_text[k] in " \t\n\r":
                k += 1
            if k < n and obj_text[k] == ":" and depth == target_depth:
                keys.add(key.strip())
            i = j + 1
            continue
        if ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
        i += 1
    return keys


def _top_keys(obj_text: str) -> set[str]:
    """顶层键名（深度 1）。"""
    return _scan_keys(obj_text, 1)


def _defect_keys(obj_text: str) -> set[str]:
    """defects 数组里对象的键名（深度 3）。"""
    return _scan_keys(obj_text, 3)


def _role_sets(text: str) -> list[set[str]]:
    """文本里出现的"角色名列表"（用 | / 、 串起来的那种）。"""
    out: list[set[str]] = []
    for m in _ROLE_RUN.finditer(text):
        parts = {p.strip() for p in re.split(r"[|/、]", m.group(0))}
        if parts & (ROLES | RETIRED_ROLES):
            out.append(parts)
    return out


def collect(overrides: dict | None = None) -> dict:
    """读四份副本 → 结构化结果。overrides 用于负向自测（注入坏副本）。"""
    overrides = overrides or {}
    rows = []
    for label, rel, needle in COPIES:
        text = overrides.get(label)
        if text is None:
            path = ROOT / rel
            text = path.read_text(encoding="utf-8") if path.is_file() else ""
        idx = text.find(needle)
        obj = _balanced_object(text, idx) if idx >= 0 else ""
        rows.append({
            "label": label,
            "file": rel,
            "found": bool(obj),
            "top_keys": _top_keys(obj) if obj else set(),
            "defect_keys": _defect_keys(obj) if obj else set(),
            "has_required": bool(obj),
            "role_sets": _role_sets(text),
        })
    return {"copies": rows}


def check(collected: dict) -> list[str]:
    """返回不一致项（空列表=一致）。"""
    problems: list[str] = []
    rows = collected["copies"]
    base = rows[0]
    if not base["found"]:
        problems.append("ops/checker.py 里找不到 GATE_SCHEMA 字面量")
    for idx_row, row in enumerate(rows):
        if not row["found"]:
            problems.append("%s：找不到 schema 字面量" % row["label"])
            continue
        missing = REQUIRED_TOP_KEYS - row["top_keys"]
        # 无工具判定用 uncertainties；inspect 会话允许再写一份 unresolved
        # （它是 uncertainties 的同义别名，agents/checker.py::to_verdict 会读）。
        allowed = set(REQUIRED_TOP_KEYS)
        if idx_row == 0:
            # 条件字段（材料含申辩/上一轮缺陷时才输出），均有消费者：
            # rebuttal_rulings 被 quad_rebuttal 消费，
            # prior_defect_status 被收敛指标对照。与 test_explorer_recall
            # [R4] 白名单同口径。
            allowed |= {"rebuttal_rulings", "prior_defect_status"}
        if idx_row > 0:
            allowed |= {"unresolved"}
        extra = row["top_keys"] - allowed
        if missing:
            problems.append("%s：顶层缺字段 %s" % (row["label"], sorted(missing)))
        if extra:
            problems.append("%s：顶层多了字段 %s（没有消费者的字段是死字段）"
                            % (row["label"], sorted(extra)))
        dmissing = REQUIRED_DEFECT_KEYS - row["defect_keys"]
        if dmissing:
            problems.append("%s：defects 里缺字段 %s" % (row["label"], sorted(dmissing)))
    for row in rows:
        for roles in row["role_sets"]:
            bad = roles & RETIRED_ROLES
            if bad:
                problems.append("%s：route_to 角色表里还有已退役角色 %s"
                                % (row["label"], sorted(bad)))
            if roles & ROLES and roles - ROLES - RETIRED_ROLES:
                problems.append("%s：route_to 角色表有未知角色 %s"
                                % (row["label"], sorted(roles - ROLES - RETIRED_ROLES)))
    return problems


def _synthetic_copies() -> list[dict]:
    """合成一份四份都合规的 collected，供 --self-test 独立验证负向检测。"""
    return [{
        "label": label, "file": rel, "found": True,
        "top_keys": set(REQUIRED_TOP_KEYS),
        "defect_keys": set(REQUIRED_DEFECT_KEYS),
        "has_required": True, "role_sets": [set(ROLES)],
    } for label, rel, _needle in COPIES]


def self_test() -> list[str]:
    """负向自测：先确认合成基线全绿，再注入缺 severity/repro，必须精确报红。"""
    rows = _synthetic_copies()
    baseline = check({"copies": rows})
    if baseline:
        return ["合成基线副本应当全绿，实际：%s" % baseline]
    rows[2]["defect_keys"] = rows[2]["defect_keys"] - {"severity", "repro"}
    bad = check({"copies": rows})
    expected = "flow/final_review.py：defects 里缺字段 ['repro', 'severity']"
    if bad != [expected]:
        return ["期望只报注入项 %r，实际 %r" % (expected, bad)]
    return []


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="checker 输出 schema 四副本一致性闸")
    ap.add_argument("--self-test", action="store_true",
                    help="负向自测：故意注入一份坏副本，必须报红")
    args = ap.parse_args(argv)

    if args.self_test:
        errors = self_test()
        if errors:
            print("自测失败：" + "；".join(errors))
            return 1
        print("自测通过：合成副本注入缺 severity/repro 的 final_review 后，"
              "闸门准确报出 1 项且基线全绿")
        print()

    collected = collect()
    problems = check(collected)
    if problems:
        print("✗ 四份 schema 副本不一致：")
        for item in problems:
            print("  - %s" % item)
        return 1
    print("✓ 四份 schema 副本一致（顶层 %d 键、defects %d 键、角色表无退役角色）"
          % (len(REQUIRED_TOP_KEYS), len(REQUIRED_DEFECT_KEYS)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
