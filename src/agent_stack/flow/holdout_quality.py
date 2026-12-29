"""生成式 holdout 判据强度评估：能失败性实测 + 行为覆盖 + 冗余。

此前生成判据只筛恒真/占位/语法/危险——一条 `assert 1+1==2` 或
`test -s README.md`（初始工作区就有）都能过筛，终审时却没有
判定力：产物做没做都通过。本模块在承诺落账前做三件事：

1. 能失败性实测：命令在空临时目录（初始态）经同一沙箱 verify
   通道实跑；初始就通过的命令无判定力，确定性剔除。环境不可
   执行（沙箱不可用/rc=127）标 unknown 不剔除——判不了不冒充
   已验证，也不误杀。
2. 行为覆盖分类：existence（仅存在性）/ behavior（内容/行为
   断言）/ unknown。全部仅存在性 = 弱判据，承诺带 quality
   降级标注落账，终审材料可见，不静默当强判据放行。
3. 冗余检测：归一化重复、同目标同类**存在性**、token 高重叠的后续
   命令剔除（不增加判定力只增加终审成本与误报面）；同目标不同断言的
   行为命令不在此列——删掉会削弱隐藏判据覆盖。

评估结果不含命令原文（只记序号/分类/目标路径），可安全进
事件账本与终审材料，不泄漏 holdout 原文。
"""
from __future__ import annotations

import re
import tempfile
from pathlib import Path

QUALITY_SCHEMA = "holdout_quality_v1"
#: 初始态实测单条超时（秒）：判据应是快速断言，慢命令在终审
#: 同样会 censored；超时标 unknown 不剔除。
PROBE_TIMEOUT_S = 15
#: token Jaccard 冗余阈值（未校准初值，只剔近重复不剔同主题）。
REDUNDANT_JACCARD = 0.85

_EXISTENCE_RX = re.compile(
    r"\btest\s+-[efdsx]\b|\[\s+-[efdsx]\b|\bls\b|"
    r"\.(exists|is_file|is_dir)\s*\(\)|os\.path\.(exists|isfile|isdir)\s*\(|"
    r"\bPath\([^)]*\)\s*$")
_BEHAVIOR_RX = re.compile(
    r"\bassert\b|==|!=|>=|<=|\bgrep\b|\brg\b|\bpytest\b|\bunittest\b|"
    r"\bimport\b[^;]*;|\.\w+\s*\([^)]*\)\s*(==|!=|in\b)|"
    r"\bin\s+(open|Path|json|text|content|output|result)\b|"
    r"json\.load|read_text|read_bytes|\.stdout\b|\bsubprocess\b|"
    r"\bcurl\b|\bwget\b|\bdiff\b|\bcmp\b|\bsha256")
# 目标只收文件路径（已知扩展名或带 /）：app.answer 这类模块属性
# 不是文件目标，收进来会把判据内部细节带进账本。
_TARGET_RX = re.compile(
    r"[\w./-]+\.(?:py|js|ts|tsx|jsx|json|md|txt|html|css|toml|yaml|yml|"
    r"sh|bin|so|dll|exe|csv|db|sqlite|png|jpg|svg|pdf|zip|lock|cfg|ini)\b|"
    r"[\w.-]+/[\w./-]+")
_TOKEN_RX = re.compile(r"[A-Za-z0-9_./-]+")


def classify(cmd: str) -> str:
    """existence / behavior / unknown。行为标记优先：既查存在又
    断言内容的命令按 behavior 计，不低估。"""
    s = str(cmd or "")
    if _BEHAVIOR_RX.search(s):
        return "behavior"
    if _EXISTENCE_RX.search(s):
        return "existence"
    return "unknown"


def targets(cmd: str) -> list[str]:
    return sorted(set(_TARGET_RX.findall(str(cmd or ""))))[:6]


def _normalized(cmd: str) -> str:
    s = re.sub(r"\s+", " ", str(cmd or "").strip().lower())
    s = s.replace("python3", "python").replace('"', "'")
    return s.rstrip(";")


def _tokens(cmd: str) -> set[str]:
    return set(_TOKEN_RX.findall(_normalized(cmd)))


def _redundant_with(cmd: str, kept: list[dict]) -> int | None:
    norm = _normalized(cmd)
    toks = _tokens(cmd)
    cls = classify(cmd)
    tgts = set(targets(cmd))
    for row in kept:
        if norm == row["_norm"]:
            return row["index"]
        if (cls == "existence" and row["class"] == "existence"
                and tgts and tgts == set(row["targets"])):
            return row["index"]
        other = row["_tokens"]
        if toks and other:
            jaccard = len(toks & other) / len(toks | other)
            if jaccard >= REDUNDANT_JACCARD:
                return row["index"]
    return None


def probe_initial(commands: list[str], *, timeout_s: int = PROBE_TIMEOUT_S,
                  runner=None) -> list[str]:
    """空目录实测每条命令：fail（初始失败=有判定力）/ pass
    （初始通过=无判定力）/ unknown（环境不可执行/超时）。

    runner 可注入（测试）；缺省走 workspace.verify 同一沙箱通道，
    与终审执行口径一致，不另开无隔离执行面。
    """
    if runner is None:
        from agent_stack.flow import workspace as WS
        def runner(cmd, wd):  # noqa: ANN001
            return WS.verify({"verify_commands": [cmd]}, wd,
                             timeout=timeout_s)
    out: list[str] = []
    with tempfile.TemporaryDirectory(prefix="holdout-probe-") as tmp:
        base = Path(tmp)
        for i, cmd in enumerate(commands):
            # 每条命令独立空子目录：前一条留下的文件不能影响后一条的
            # 初始态实测结果（否则剔除/保留排序会互相污染）。
            wd = base / f"probe-{i}"
            wd.mkdir(parents=True, exist_ok=True)
            try:
                ok, detail = runner(cmd, wd)
            except Exception:  # noqa: BLE001  # noqa: swallow（实测异常=判不了，标 unknown 不误杀）
                out.append("unknown")
                continue
            detail = str(detail or "")
            if detail.endswith("||VERIFY_ENV") or "TimeoutExpired" in detail:
                out.append("unknown")
            else:
                out.append("pass" if ok else "fail")
    return out


def _classify_keep_row(i: int, cmd: str, initial_state: str,
                       kept_rows: list[dict]):
    """判定单行去留：返回 (展示行, 状态 initial/redundant/kept, 归一化行)。

    状态为 kept 时第三个返回值是带 _norm/_tokens 的去重索引行；否则 None。
    """
    row = {"index": i, "class": classify(cmd),
           "targets": targets(cmd), "initial": initial_state,
           "kept": False, "removed": ""}
    if initial_state == "pass":
        row["removed"] = "initial_pass"
        return row, "initial", None
    dup = _redundant_with(cmd, kept_rows)
    if dup is not None:
        row["removed"] = f"redundant_with:{dup}"
        return row, "redundant", None
    row["kept"] = True
    norm_row = {**row, "_norm": _normalized(cmd), "_tokens": _tokens(cmd)}
    return row, "kept", norm_row


def _weak_reasons(kept: list[str], rows: list[dict],
                  behavior: int, existence: int) -> list[str]:
    """保留命令的 weak 标记：无行为断言/初始未探测。"""
    reasons: list[str] = []
    if kept and behavior == 0:
        reasons.append("existence_only" if existence else
                       "no_behavior_assertion")
    if kept and any(r["initial"] == "unknown" for r in rows if r["kept"]):
        reasons.append("initial_unprobed")
    return reasons


def assess(commands, *, probe: bool = True, runner=None,
           timeout_s: int = PROBE_TIMEOUT_S) -> tuple[list[str], dict]:
    """返回 (保留命令, quality 评估)。剔除初始通过与冗余命令；
    全部仅存在性/无行为断言标 weak。quality 不含命令原文。"""
    cmds = [str(c or "").strip() for c in (commands or [])]
    cmds = [c for c in cmds if c]
    initial = (probe_initial(cmds, timeout_s=timeout_s, runner=runner)
               if probe and cmds else ["unknown"] * len(cmds))
    kept_rows: list[dict] = []
    kept: list[str] = []
    rows: list[dict] = []
    removed_initial = removed_redundant = 0
    for i, cmd in enumerate(cmds):
        row, status, norm_row = _classify_keep_row(
            i, cmd, initial[i], kept_rows)
        rows.append(row)
        if status == "initial":
            removed_initial += 1
        elif status == "redundant":
            removed_redundant += 1
        else:
            kept.append(cmd)
            kept_rows.append(norm_row)
    kept_classes = [r["class"] for r in rows if r["kept"]]
    behavior = kept_classes.count("behavior")
    existence = kept_classes.count("existence")
    weak_reasons = _weak_reasons(kept, rows, behavior, existence)
    quality = {
        "schema": QUALITY_SCHEMA,
        "status": ("empty" if not kept else
                   "weak" if weak_reasons else "strong"),
        "weak_reasons": weak_reasons,
        "generated": len(cmds),
        "kept": len(kept),
        "removed_initial_pass": removed_initial,
        "removed_redundant": removed_redundant,
        "behavior": behavior,
        "existence": existence,
        "unknown_class": kept_classes.count("unknown"),
        "rows": rows,
    }
    return kept, quality


__all__ = ["QUALITY_SCHEMA", "PROBE_TIMEOUT_S", "classify", "targets",
           "probe_initial", "assess"]
