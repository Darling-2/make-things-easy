"""检查者 —— 批判性审查，四个判位 + 终审。

两种模式，**用途不同，不要混用**：

| 模式 | 有工具 | 用在哪 | 为什么 |
|---|---|---|---|
| `judge()` | 无 | 工作流内循环、规划审查 | 判"这份产物对不对"。给工具会让它去替生产者重做一遍，判断被过程污染 |
| `inspect()` | 快照内可执行；无快照只读 | 终审、管理者复核 | 核对系统事实和验证，绝不在真实目录执行 |

v2 只有 `judge` 一种，于是终审也只能看材料——实测形态：终审说"未见冲突"，
而实际上新增的函数名与已有模块重名。它没工具，查不了。

三条硬约束（针对 v2 实测的病）：
1. **缺陷必须有位置和修复**。没有的降级为 `vague`，不进返工清单。
   v2 的 `t1-043227` 连跑 8 轮，每轮缺陷都是"你改了 hello.txt"，
   生产者每轮都改——因为没人告诉它"Makefile 的 create 该用 `>`"。
2. **重复、A-B-A、连续大部重叠 → 独立仲裁一次，否则 stalled**。
   指纹含规范文件、分类与描述；不能把同文件的不同 bug 合并。
3. **判过要担责**。`pass/accept` 带 blocker/major → revise；minor 仅建议。
   两条 dict 入口共用 `ops/checker.normalize`，明确否决不自动放行。
"""

from __future__ import annotations

import posixpath
import re
import tempfile
import unicodedata
from pathlib import Path

from agent_stack.contracts import (
    Defect,
    DefectCategory,
    DefectSeverity,
    ReviewGate,
    Verdict,
    VerdictKind,
)
from dataclasses import replace as _replace

from agent_stack.runtime.paths import stack_root
from agent_stack.core.jsonx import find_json_object

#: 动态路由的语义说明（inspect 提示词内嵌）。口径三处同步：本常量、
#: ops/checker.py GATE_SCHEMA 的 route_to 字段说明、roles/checker.md「返工时
#: 可用 route_to 指名」。2026-11-13 深检：三处只写了两处——工作流审查用的
#: inspect 提示词没告诉检查者这个选项是什么，全史 route_to 只触发过 1 次，
#: 「缺调研就派探索者」的纠错回路等于没通电。改措辞必须三处一起改。
ROUTE_TO_RULE = (
    "- `route_to` 指名下一棒：**只在缺陷的根因是缺调研/缺事实/缺别的工种**"
    "时才填（explorer|planner|executor|assembler；"
    "例：拿不准外部契约、缺官方依据、缺现状对比 → explorer；"
    "需要重新拆分子系统 → planner；需要汇总多来源材料 → assembler）；"
    "实现缺陷留空，由原生产者返工")

from agent_stack.agents.base import Agent, AgentTask


# ── 结构化转换 ──────────────────────────────────────────────
_SEVERITIES = {x.value for x in DefectSeverity}
_CATEGORIES = {x.value for x in DefectCategory}


def _as_defect(x) -> Defect:
    """把检查者的一条缺陷统一成 `Defect`。

    模型可能给三种形状：`{"where","what","fix"}`、纯字符串、或带额外键。
    只认前两种，其余当字符串处理——**不猜**。猜错会把一句"整体质量一般"
    变成一条带位置的缺陷，然后生产者照着假位置改。
    """
    if isinstance(x, dict):
        sev = str(x.get("severity") or "").strip().lower()
        cat = str(x.get("category") or "").strip().lower()
        rep = x.get("repro")
        return Defect(
            where=str(x.get("where") or "").strip()[:200],
            what=str(x.get("what") or "").strip()[:600],
            fix=str(x.get("fix") or "").strip()[:600],
            severity=sev if sev in _SEVERITIES else DefectSeverity.BLOCKER.value,
            category=cat if cat in _CATEGORIES else DefectCategory.CORRECTNESS.value,
            repro=rep if isinstance(rep, dict) else {},
        )
    return Defect(what=str(x).strip()[:600])


def _text_items(value) -> list[str]:
    """把 list/tuple/标量统一成人读字符串列表（None/空 → []）。"""
    if isinstance(value, (list, tuple)):
        return [str(x) for x in value]
    return [str(value)] if value else []


def _merge_unresolved(raw: dict) -> list[str]:
    """questions/unresolved/uncertainties 三种叫法的并集，保序去重。"""
    return list(dict.fromkeys(
        _text_items(raw.get("questions")) + _text_items(raw.get("unresolved"))
        + _text_items(raw.get("uncertainties"))))


def _verdict_confidence(raw: dict) -> float:
    """优先用 5 分制 score 归一；没有 score 时回退 confidence 原值。"""
    if raw.get("score"):
        return float(raw.get("score") or 0) / 5.0
    return float(raw.get("confidence") or 0.0)


def _apply_cross_family_guard(raw: dict, verdict: str, infra: bool):
    """同家族审查却给 pass/accept 时 fail-closed 改成 error+infra。

    会就地把跨家族原因插到 reasons 最前；返回更新后的 `(verdict, infra)`。
    """
    if (verdict in ("pass", "accept") and raw.get("producer_model")
            and not raw.get("cross_family")):
        verdict, infra = "error", True
        raw["reasons"] = ["审查模型身份未满足跨家族约束"] + raw["reasons"]
    return verdict, infra


def _verdict_effort(raw: dict) -> dict:
    """effort 仅在是 dict 时透传，否则为空（不猜形状）。"""
    effort = raw.get("effort")
    return dict(effort) if isinstance(effort, dict) else {}


def to_verdict(raw: dict, *, gate: str = "execute", round_no: int = 0) -> Verdict:
    """`ops/checker.judge()` 的 dict → 结构化 `Verdict`。

    为什么还要转一次：`judge` 的输出是给"人读日志"设计的（`defects` 是
    list，元素可能是 dict 也可能是 str）。流程层需要**可断言**的东西——
    "这条缺陷有没有位置"必须是一个属性，不是一段正则。

    **`error ⇒ infra` 这条不变式装在这里，而不是装在调用方**：
    `ops/checker.normalize()` 里有同样的规则，但走会话的复核（`inspect()`）
    不经过 normalize——它自己拼一个 `{"verdict": "error"}` 就进来了。2026-11-04
    实测：终审裁判答了一段 `<audio controls src="https://www.openai.fm/...">`，
    JSON 解析失败 → `verdict=error, infra=False` → `final_review` 把它当成
    "判了不合格"，烧掉一轮 `final_rounds`，还打回汇总者去修一个**不存在**的
    缺陷（反馈文本是"（检查者未给出具体缺陷）"）。词汇表与归类规则写两份，
    就必然有一份漏掉某个入口；这里是所有 dict → Verdict 的必经点。
    """
    from agent_stack.ops import checker as GATE
    raw = raw or {}
    raw = GATE.normalize(raw, producer_model=str(raw.get("producer_model") or ""))
    issues = [_as_defect(x) for x in raw["defects"]]
    verdict, infra = _apply_cross_family_guard(
        raw, raw["verdict"], raw["infra"])
    return Verdict(
        verdict=verdict,
        defects=[str(x) for x in (raw.get("defects") or [])],
        reasons=[str(x) for x in (raw.get("reasons") or [])],
        # uncertainties 与 unresolved 是同一件事的两种叫法（无工具判定用
        # uncertainties，inspect 用 unresolved）：并集合并，两份都不丢。
        unresolved=_merge_unresolved(raw),
        confidence=_verdict_confidence(raw),
        auditor_model=str(raw.get("auditor_model") or ""),
        infra=infra,
        audited_at=str(raw.get("audited_at") or ""),
        issues=issues,
        suggestions=[str(x) for x in (raw.get("suggestions") or [])],
        gate=gate,
        round=round_no,
        cross_family=bool(raw.get("cross_family")),
        producer_model=str(raw.get("producer_model") or ""),
        # effort/shallow 是 Verdict 契约字段（评审投入与深度下限）：
        # dict 入口不带过来，落盘的裁决就永远查不到评审深度。
        effort=_verdict_effort(raw),
        shallow=bool(raw.get("shallow")),
        route_to=raw["route_to"],
    )


def enforce_verdict(v: Verdict) -> Verdict:
    """流程也防守直接构造的 Verdict；不修改契约或丢掉 effort/repro_ok。"""
    from agent_stack.ops import checker as GATE
    raw = GATE.normalize({"verdict": v.verdict, "infra": v.infra,
                          "defects": [d.to_dict() for d in v.issues] or v.defects,
                          "suggestions": list(v.suggestions), "reasons": list(v.reasons)})
    return _replace(v, verdict=raw["verdict"], infra=raw["infra"],
                    reasons=raw["reasons"], suggestions=raw["suggestions"])


def _text_key(text: str) -> str:
    # 保留运算符/标识符，不能把 != 和 == 或不同 bug 合并。
    text = unicodedata.normalize("NFKC", str(text or "")).casefold()
    return re.sub(r"\s+", " ", text).strip().rstrip("。.;；")


def _file_key(where: str, cwd=None) -> str:
    path = unicodedata.normalize("NFKC", str(where or "")).strip().strip("`\"")
    path = path.replace("\\", "/")
    path = re.sub(r"(?::\d+(?::\d+)?(?:-\d+)?|#L\d+(?:-L?\d+)?)$", "", path)
    path = posixpath.normpath(path)
    root = str(cwd or stack_root()).replace("\\", "/").rstrip("/")
    if path.casefold().startswith(root.casefold() + "/"):
        path = path[len(root) + 1:]
    # 没有工作区上下文的绝对路径仍变成规范的 root-relative 形态。
    path = re.sub(r"^[A-Za-z]:/", "", path).lstrip("/")
    return path.casefold()


def defect_keys(v: Verdict, *, cwd=None) -> list[str]:
    """相对文件 + category + 规一描述；不含行号/fix，不截断导致碰撞。"""
    blocking = [d for d in v.issues if str(d.severity).lower() != "minor"]
    items = blocking or v.issues
    keys = {f"{_file_key(d.where, cwd)}|{_text_key(d.category)}|{_text_key(d.what)}"
            for d in items if d.what.strip()}
    if not v.issues:
        keys.update(f"|correctness|{_text_key(d)}" for d in v.defects if str(d).strip())
    return sorted(keys)


def arbitration_safe(original: Verdict, candidate: Verdict, producer_model: str,
                     *, cwd=None) -> bool:
    """独立性必须重新算；保留的真实阻塞 issue 不能仅改 severity 后放行。"""
    from agent_stack.ops import checker as GATE
    pf, of, af = (GATE.model_family(m) for m in
                  (producer_model, original.auditor_model, candidate.auditor_model))
    if not (pf and of and af and af not in {pf, of}):
        return False
    if candidate.passed and any(d.repro_ok is True and d.severity != "minor"
                                for d in original.issues):
        return False
    old = _replace(original, issues=[d for d in original.issues
                                    if str(d.severity).lower() != "minor"])
    minor = _replace(candidate, defects=[], issues=[d for d in candidate.issues
                                                  if str(d.severity).lower() == "minor"])
    return not (set(defect_keys(old, cwd=cwd)) & set(defect_keys(minor, cwd=cwd)))


# ── 可执行评审的支撑（V5-D3）────────────────────────────────
def _snapshot_workspace(cwd, log=None) -> Path | None:
    """把被审工作区复制成**一次性副本**，评审在副本里跑。

    git 仓库 → `git clone --shared`（秒级、不复制对象库）；不是仓库 →
    `cp -a`。复制失败返回 None：只读核对原目录，禁用执行工具及 repro 重放。
    """
    from agent_stack.ports import exec as PEXEC
    from agent_stack.ports import gitcmd as GITCMD
    cwd = Path(cwd)
    if not cwd.is_dir():
        return None
    snap = Path(tempfile.mkdtemp(prefix="review-snap-")) / "ws"
    if (cwd / ".git").exists():
        r = GITCMD.run(["clone", "--quiet", "--shared",
                        str(cwd), str(snap)], config_root=cwd, timeout=120)
    else:
        r = PEXEC.run(["cp", "-a", str(cwd) + "/.", str(snap)], timeout=300)
    if r.rc != 0:
        (log or (lambda m: None))(
            f"  ! 评审副本创建失败（rc={r.rc}），原目录仅只读评审")
        return None
    return snap


def _git_state(cwd) -> tuple:
    """(HEAD, status --porcelain) —— 评审前后各取一次核对完整性。

    **过滤字节码噪声**：评审者在副本里跑测试会在真实工作区留下
    `__pycache__`/`.pyc`（同进程导入也会），以及执行者流水 `progress.jsonl`。
    它们不是"评审者改了真目录"的证据；不过滤会让 `review.escaped` 变成
    假警报（2026-11-12 实测：m4 的终审被判逃逸，而真实代码一个字节没动）。
    只过滤这些**非产物**路径，源码/文档/配置的改动仍然会被抓到。
    """
    from agent_stack.ports import gitcmd as GITCMD
    try:
        head = GITCMD.run(["rev-parse", "HEAD"], cwd=cwd, timeout=10)
        st = GITCMD.run(["status", "--porcelain"], cwd=cwd, timeout=10)
        lines = [ln for ln in (st.out or "").splitlines()
                 if "__pycache__" not in ln and not ln.rstrip().endswith(".pyc")
                 and "progress.jsonl" not in ln]
        return (head.out.strip(), "\n".join(lines))
    except Exception:  # noqa: BLE001  # noqa: swallow（非 git 目录：完整性核对退化为不存在）
        return (None, None)


def _session_effort(session_id: str) -> dict:
    """评审会话的投入（从会话库读，不采信模型自述）。

    `found=False` = 哪个库里都没有这条会话，**投入不可核**——不可核不等于
    很浅。判浅会重派一整条会话（实测 9–18 分钟墙钟 + 一整套上游配额），
    拿"我量不到"当"他偷懒"的证据，就是把测量故障记在评审者头上。

    为什么要遍历全部 profile 库：会话记在**所属 profile** 的库里，而终审
    跑在 `--profile worker`。原来这里打开第一个库（主库）就 `break`，
    主库最新一行停在 2026-11-03，于是 11-06 起每条评审都读出全 0，
    `shallow` 恒真，交付线在终审反复重派直到判死。`ports/session.usage`
    的注释警告过同一类静默失效，这个函数把它重新踩了一遍。

    执行次数按会话库里真实记录的 `tool_name` 数：代码执行工具在库里叫
    **`execute_code`**，不是能力清单里那个 `code_execution`——只写后者
    会把跑过代码的评审也算成 0 次执行。
    """
    import sqlite3
    from agent_stack.ports import session as PSESSION
    out = {"tool_calls": 0, "executions": 0, "output_tokens": 0,
           "found": False}
    if not session_id:
        return out
    for db in PSESSION.default_dbs():
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        except sqlite3.Error:  # noqa: swallow（这个库打不开换下一个）
            continue
        try:
            r = con.execute(
                "select tool_call_count, coalesce(output_tokens,0)"
                " from sessions where id = ?", (session_id,)).fetchone()
            if not r:
                con.close()
                continue        # 这条会话不在这个库里，接着找下一个
            out["tool_calls"] = int(r[0] or 0)
            out["output_tokens"] = int(r[1] or 0)
            ex = con.execute(
                "select count(*) from messages where session_id = ?"
                " and tool_name in ('terminal','execute_code',"
                "'code_execution')",
                (session_id,)).fetchone()
            out["executions"] = int(ex[0] or 0) if ex else 0
            out["found"] = True
            con.close()
            break
        except sqlite3.Error:  # noqa: swallow（schema 不合就换下一个库）
            con.close()
            continue
    return out


def _is_shallow(effort: dict, log=None, *, executable: bool = True,
                floor: dict | None = None) -> bool:
    """这条评审算不算"浅"。`found=False` 一律不算（不可核 ≠ 偷懒）。"""
    from agent_stack.core import capabilities as CAP

    if not effort.get("found"):
        (log or (lambda m: None))(
            "  ! 评审会话在全部 profile 库里都查不到，投入不可核——"
            "不判浅（判浅要重派一整条会话）")
        return False
    # floor：项目工作流画像抬高的下限（只可能 ≥ 全局，见 workflow_profile
    # 的归一化方向）。没有画像时退回全局 REVIEW_DEPTH，行为一字不变。
    limit = floor if floor else CAP.REVIEW_DEPTH
    short = [k for k, key in (("tool_calls", "min_tool_calls"),
                              ("executions", "min_exec"),
                              ("output_tokens", "min_output_tokens"))
             if (executable or k != "executions") and effort[k] < limit[key]]
    return bool(short)


def _verdict_obj(res, log) -> dict:
    """把一条评审会话的输出解析成裁决 dict。

    解析不出来要记**原文开头**：只写"未产出可解析 JSON"的话，下一次同样
    只能看到"error｜0 条可执行缺陷"，而真相是模型答了一段音频标签——这两种
    "没判成"要区分，前者要换会话，后者要等上游。
    """
    import json as _json
    try:
        obj = _json.loads(find_json_object(res.out))
    except (ValueError, TypeError):
        head = " ".join(str(res.out or "").split())[:200]
        log(f"  ! 复核未产出可解析 JSON（rc={res.rc}）：{head}")
        obj = {"verdict": VerdictKind.ERROR.value,
               "reasons": [f"复核未产出可解析 JSON（rc={res.rc}）：{head}"]}
    return obj if isinstance(obj, dict) else {}


def _judged(obj: dict) -> bool:
    """这一条会话**判成了**没有（跑成了 ≠ 判过了，也不等于判过了）。"""
    return str(obj.get("verdict") or "") not in ("", VerdictKind.ERROR.value)


def _replay_repro(cmd: str, cwd: Path | None) -> tuple[bool, str]:
    """在评审副本里重放 repro.cmd。得出（rc==0）= 可核缺陷。"""
    from agent_stack.ports import exec as PEXEC
    from agent_stack.runtime import sandbox as SB
    if SB.refuse_reason(cmd):
        return False, "命令被沙箱拒绝"
    try:
        if cwd is None or not SB.available():
            return False, "缺少隔离副本或平台原生沙箱，拒绝重放"
        argv, _ = SB.wrap(cmd, Path(cwd))
        r = PEXEC.run(argv, cwd=str(cwd), timeout=90)
        return r.rc == 0, f"rc={r.rc} {(r.out or '')[:80]}"
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（重放失败=unverifiable，不是缺陷成立）
        return False, f"{type(exc).__name__}: {exc}"[:80]


# ── 检查者 ──────────────────────────────────────────────────
def _replay_issues(v: Verdict, snap) -> dict[str, str]:
    reps: dict[str, str] = {}
    for d in v.issues:
        if d.severity not in (DefectSeverity.BLOCKER.value,
                              DefectSeverity.MAJOR.value):
            continue
        cmd = str((d.repro or {}).get("cmd") or "").strip()
        if not cmd:
            reps[d.where or d.what[:40]] = "missing"
            continue
        if snap is None:
            reps[d.where or d.what[:40]] = "unverified:no_snapshot"
            continue
        ok, detail = _replay_repro(cmd, snap)
        reps[d.where or d.what[:40]] = "ok" if ok else f"fail:{detail[:60]}"
    return reps


def _apply_repro(v: Verdict, reps: dict[str, str]) -> Verdict:
    if not reps:
        return v
    issues = []
    for d in v.issues:
        key = d.where or d.what[:40]
        if key in reps:
            ok = reps[key] == "ok"
            d = _replace(d, repro_ok=ok)
        issues.append(d)
    return _replace(v, issues=issues)


class Checker(Agent):
    """检查者。`role` 固定，`gate` 由调用方按判位指定。"""

    role = "checker"

    def __init__(self, gate: str = ReviewGate.EXECUTE.value, log=None):
        self.gate = gate
        self._log = log or (lambda m: None)

    # ── 会话形态（终审 / 复核用）───────────────────────────
    def prompt_body(self, task: AgentTask) -> str:
        """`inspect()` 走 `act()`，所以需要这个。

        为什么检查者也要有 `prompt_body`：终审是**带工具的会话**，
        不是一次 `complete_json` 调用。它要能自己决定读哪个文件。
        材料由调用方给（`task.material`），这里只补"你是谁、怎么判、输出什么"。

        实测踩过：没实现这个方法时，`inspect()` 直接抛
        `NotImplementedError`，被上层记成"终审上游不可用"——
        一个纯代码错误伪装成了网络问题，连续两轮都查不出原因。
        """
        executable = task.feedback.startswith("[review:snapshot]")
        boundary = (
            "你是检查者。本次 cwd 是控制面创建的一次性快照副本。"
            "可以仅在此副本内执行验证命令；不能修复产物后冒充原产物通过，"
            "不能访问或执行真实工作区，也不能写真实目录。"
            if executable else
            "你是检查者。本次只有只读工具（file / web / search）。"
            "快照不可用，不得运行任何命令、不得改文件；"
            "只读核对事实，不能声称已执行验证。")
        parts = [boundary]
        if task.goal:
            parts.append(f"# 你要判什么\n{task.goal}")
        if task.material:
            parts.append(f"# 材料\n{task.material}")
        parts.append(
            "# 判定纪律\n"
            "- 结论必须有出处：`文件:行号` 或一条你实际读到的内容\n"
            "- 缺陷必须给 `where` 与 `fix`，没有位置的不算缺陷\n"
            "- **blocker/major 必须附 repro**（cmd + 步骤 + 期望 vs 实际），"
            "仅在快照可用时控制面重放；不可重放不代表问题不存在\n"
            + ("- 仅在当前快照中用命令验证产物行为，不得修复后判过\n"
               if executable else "- 只读核对给定 verify 输出；需要执行但证据不足就 reject\n")
            + "- 没有已知 blocker/major 且满足目标才给 pass；minor 只作建议\n"
            + ROUTE_TO_RULE + "\n"
            + "- **只引用材料里真实存在的位置**：`where` 的文件:行号必须在材料里"
            "出现过；没有那个文件就写段落标题或原文片段，不要编造行号\n"
            + "- **分数会被程序按阈值核对**：confidence/evidence_coverage 取 "
            "0.0-1.0，常态阈值 0.5、单家族降级 0.75；低于阈值 pass 会被降级返工，"
            "降级审查里不给分数等于不合格\n"
            "- **不要为了显得严格而挑刺**：产物达标、继续改的收益小于代价时就放行\n\n"
            "# 输出\n"
            "只输出 JSON（字段口径与 ops/checker.py 的 GATE_SCHEMA 一致；"
            "本会话用 pass|reject 词汇，无工具判定用 accept|revise|abandon）：\n"
            '{"verdict":"pass|reject","route_to":"","confidence":0.0,'
            '"evidence_coverage":0.0,"complete":true,'
            '"uncertainties":[],'
            '"defects":[{"where":"文件:行号","what":"问题","fix":"怎么改",'
            '"severity":"blocker|major|minor",'
            '"category":"correctness|security|coupling|testability|scope|performance|docs|conflict|duplication|reuse",'
            '"repro":{"cmd":"复现命令","steps":[],"expected":"期望","actual":"实际"}}],'
            '"reasons":[],"unresolved":[],"suggestions":[]}'
        )
        return "\n\n".join(parts)

    # ── 无工具判定（工作流内循环）──────────────────────────
    def judge(self, material: str, *, producer_model: str = "",
              goal: str = "", evidence: str = "",
              history: list[str] | None = None,
              round_no: int = 0, gate: str = "") -> Verdict:
        """跑一次判定。`gate` 显式传入时**覆盖**实例的 gate。

        为什么要这个覆盖：`review_loop` 是通用的，它只知道"这个单元属于
        哪个判位"，不知道检查者是怎么被构造的。让它去构造检查者就把
        流程和角色耦合起来了。所以由调用方传 gate，检查者接受它。

        这是实测踩出来的：`review_loop` 传 `gate=`，而这里没有这个参数，
        端到端跑第一个 topic 就在规划阶段 TypeError——单元测试里用的是
        假 checker（签名宽松），所以没抓到。为此在 `test_review_loop`
        里加了一条**真签名兼容性**断言。
        """
        from agent_stack.ops import checker as GATE
        g = str(gate or self.gate)
        raw = GATE.judge(material, gate=g,
                         producer_model=producer_model, goal=goal,
                         evidence=evidence, history=history)
        v = to_verdict(raw, gate=g, round_no=round_no)
        self._note_vague(v)
        return v

    def arbitrate(self, material: str, verdict: Verdict, *, producer_model: str,
                  gate: str, round_no: int, history: list[list[str]]) -> Verdict:
        """一次薄 HTTP 独立仲裁：不重做产物、不降验收标准。"""
        from agent_stack.ops import checker as GATE
        pf, of = (GATE.model_family(m) for m in
                  (producer_model, verdict.auditor_model))
        if not (pf and of):
            return _replace(verdict, effort={**verdict.effort, "arbitration": {
                "outcome": "no_independent_auditor", "auditor": "", "cross_family": False}})
        raw = GATE.judge(
            material, gate=gate, producer_model=producer_model,
            exclude_family_extra=",".join(sorted({pf, of})), require_independent=True,
            arbitration={"round": round_no, "original": verdict.to_dict(),
                         "history": history, "previous_keys": history[-2] if len(history) > 1 else []})
        candidate = to_verdict(raw, gate=gate, round_no=round_no)
        safe = arbitration_safe(verdict, candidate, producer_model)
        outcome = "infra" if candidate.infra else "independent" if safe else "invalid_auditor_or_downgrade"
        stamp = {"outcome": outcome, "auditor": candidate.auditor_model,
                 "cross_family": candidate.cross_family, "verdict": candidate.to_dict()}
        # 仲裁没跑成/不独立不能抹掉原 issue；原裁决带失败留痕交回流程。
        chosen = candidate if safe and not candidate.infra else verdict
        return _replace(chosen, effort={**chosen.effort, "arbitration": stamp})

    # ── 只读复核（终审 / 管理者）───────────────────────────
    def _inspect_act(self, task2: AgentTask, *, store, tracker, llm, _lg,
                     toolsets, model: str, fresh_reason: str):
        res = self.act(task2, store=store, tracker=tracker, llm=llm,
                       log=_lg, toolsets=toolsets,
                       model=model, fresh_reason=fresh_reason, sandbox=True)
        if (getattr(res, "blocked", False)
                and "CONTEXT_LIMIT" in str(getattr(res, "reason", "") or "")):
            # 会话槽交接已达上限（max_handoffs 闸；交接计数是**槽位终身账**，
            # 见 agents/handoff.py handoff_count）。续槽在预算闸处必然再封，
            # 返回 rc=1 空输出。审查者判的是**当下的材料**，没有必须继承的
            # 记忆——就地重开一条新会话重跑（同一裁判），而不是把空输出上交
            # 流程层被当"上游抖动"pause/resume 空转（实测 2026-11-12
            # replay-wp7e 终审槽封死后空转 5+ 个周期）。只重试一次：新会话
            # 自身再撞闸就照常上交，由 FinalRetry 的下一轮 fresh 兜底。
            _lg("  ↻ 复核槽交接已达上限——审查者无记忆依赖，重开新会话重跑")
            res = self.act(task2, store=store, tracker=tracker, llm=llm,
                           log=_lg, toolsets=toolsets, model=model,
                           fresh_reason="复核槽交接已达上限，重开审查会话",
                           sandbox=True)
        return res

    def _inspect_escape_check(self, task: AgentTask, store, real_state,
                              snap, res, _lg) -> None:
        """真实工作区完整性：评审会话跑在副本里，真目录若被动了 = 越狱。"""
        if snap is not None and _git_state(task.cwd) != real_state:
            _lg("  ⚠ 评审会话写入了真实工作区（应在副本里跑）——已记入账本")
            try:
                if store is not None and getattr(task, "topic", ""):
                    store.append_event(task.topic, {
                        "event": "review.escaped", "who": self.role,
                        "session": res.session_id})
            except Exception:  # noqa: BLE001  # noqa: swallow（账本写不进也要把报警打出来）
                pass

    def _inspect_judge_obj(self, res, _lg) -> dict:
        obj = _verdict_obj(res, _lg)
        if (not _judged(obj) and str(res.out or "").strip()
                and str(getattr(res, "model", "") or "").strip()):
            # 裁决**答了话但不可解析**：session 层的形状检测只认音频整段和
            # canned 短语，Copilot 网页文本/乱码这类第三类垃圾漏到这一层
            # （实测 8 条 rc=0 垃圾裁决进 final.infra）。给这个模型记一次软
            # 失败：不记的话供给学习与冷却永远不知道它在裁决位产垃圾，
            # 下一轮终审还选它，垃圾循环到下一个 topic。cool=600 同 noop
            # 口径；fails+1 让 ok_rate 学习一并看到。
            try:
                from agent_stack.gateways.model import policy as _PVG
                _PVG.fail(str(res.model), "gateway",
                          reason="verdict 输出不可解析 cool=600")
            except Exception:  # noqa: BLE001  # noqa: swallow（供给状态写不进不影响裁决流）
                pass
        return obj

    def _inspect_floor(self, task: AgentTask, store):
        try:
            from agent_stack.core import workflow_profile as WP
            return WP.depth_floor(store, str(getattr(task, "topic", "") or ""))
        except Exception:  # noqa: BLE001  # noqa: swallow（画像读不到=全局下限）
            return None

    def _inspect_effort_check(self, task2: AgentTask, res, obj: dict, *,
                              store, tracker, llm, _lg, toolsets, model: str,
                              executable: bool, floor):
        """深度下限：effort 从会话库读（不采信模型自述）。不达标 → 换新会话
        重派一次；仍不达标 → shallow=True 上交（调用方不烧轮次）。

        三道止损，都是 2026-11-06 现场付过学费的：
          · 重派之后**必须换新裁决**。原来只换了 `res`（用来盖 effort 与
            会话号），`obj` 还是浅评审那一条答的——重派白花一整条会话的钱，
            交回流程层的仍是原来那份判断。
          · 没判成（verdict=error，多半是上游不可用）时不查深度：那条会话
            根本没评审过任何东西，再为"浅"重派是把 infra 故障按两遍钱，
            而 `_infra_gate` 已经在管这类重来了。
          · 库里查不到这条会话（found=False）时也不判浅：测量不可核不等于
            评审者偷懒。
        """
        effort = _session_effort(res.session_id)
        shallow = _judged(obj) and _is_shallow(effort, _lg,
                                               executable=executable,
                                               floor=floor)
        if shallow:
            _lg(f"  ⊘ 浅评审（{effort}），重派一次新会话")
            res = self.act(task2, store=store, tracker=tracker, llm=llm,
                           log=_lg, toolsets=toolsets,
                           model=model,
                           fresh_reason="上一条评审会话太浅（shallow_review），重派")
            obj = _verdict_obj(res, _lg)
            effort = _session_effort(res.session_id)
            shallow = _judged(obj) and _is_shallow(effort, _lg,
                                                   executable=executable,
                                                   floor=floor)
            if shallow:
                _lg("  ⊘ 重派后仍浅：按 shallow 上交，不烧本轮轮次")
                try:
                    obj.setdefault("reasons", []).append(
                        "评审两次都不达深度下限（shallow_review），本结论不可信")
                except Exception:  # noqa: BLE001  # noqa: swallow（obj 形状意外时保住主路径）
                    pass
        return res, obj, effort, shallow

    def inspect(self, task: AgentTask, *, store=None, tracker=None,
                llm=None, log=None, model: str = "",
                producer_model: str = "",
                fresh_reason: str = "") -> tuple[Verdict, str]:
        """隔离复核：快照内可执行，无快照仅只读。返回 `(Verdict, 原文)`。

        用 `act()` 走完整会话，所以它也有上下文交接能力——终审读几十个文件
        一样会超窗口。

        只读是显式传进去的（`toolsets=CAP.REVIEW_TOOLSETS`），不是改全局常量。
        快照副本只是材料副本，真正隔离由 `sandbox=True` 的 bwrap 提供。
        原来这里写的是"工具集由 `role_toolsets(\"checker\")` 给，这里不改"，
        而那个映射**从来没有存在过**：`role_toolsets("checker")` 返回全量，
        那个 patch 又只改常量、不改读它的路径，于是它既无效又谎报——
        终审实际拿着 `terminal` + `delegation` 在跑。检查者能执行，就等于
        它可以自己把被审的东西改掉再判通过，"生产者改 / 审查者判"这条线
        只剩提示词里一句话。为什么按角色名映射不行，见
        `core/capabilities.py` 里 `REVIEW_TOOLSETS` 上方那段。

        `toolsets` 会一路带进交接后的新会话（`base.act` → `handoff.rotate`），
        否则最容易超限的终审恰好在换人那一刻把只读丢掉。

        `model` 钉死这一轮的裁判（终审用 `choose_auditor` 挑出来的那个），
        同样带进交接。**不钉就是让默认链替我们决定谁判**——那条链不认识
        生产者，挑回来的完全可能是同一家，而裁决上仍写着"审查通过"。
        `producer_model` 只用于留痕：把"判的是谁写的"和"谁判的"一起盖章，
        这样 `cross_family` 是算出来的，不是猜的。

        `fresh_reason` 非空 = **不续**上一条复核会话，新开一条（原因会写进会话
        账本的 note）。终审最容易撞上"上一条会话里的回答本身就是坏的"：
        裁判答了一段 `<audio …>`，那句话已经进了它自己的历史，续它的下一轮
        会照着再答一遍——坏记忆会自我复制。和 `act()` 的同一参数同源，只是
        这里由流程层决定（它才知道上一轮判成了没有）。

        ── 可执行评审（V5-D3，2026-11-06）──────────────────────
        评审在**产物快照副本**里进行：`task.cwd` 是 git 仓库时用
        `git clone --shared` 复制一份（非仓库退回 `cp -a`），评审会话的
        cwd 是副本，工具集换成 `REVIEW_EXEC_TOOLSETS`（含 terminal 与
        code_execution）——审查者能执行、能装依赖进副本、能跑端到端，
        真实工作区物理不动。评审结束后核对真实工作区的 git 状态与
        HEAD：变了 = 会话越狱写了真目录，账本报警（fail-safe）。
        产出校验三件套：
          · 深度下限（`REVIEW_DEPTH`）：不达标的评审判 shallow，
            **换一个新会话重派一次**；仍浅 → `shallow=True` 上交，
            调用方不烧轮次（不合格的是评审者，不是产物）。
          · effort 盖章（tool_calls / executions / output_tokens）
            从会话库读，不采信模型自述。
          · Repro 重放：blocker/major 的 `repro.cmd` 在同一份副本里由
            控制面重放——重放得出 = 可核缺陷；重放不出 = unverifiable，
            保留原严重度，不以验证失败为理由放行。无快照时完全禁止重放。
        """
        from agent_stack.core import capabilities as CAP

        _lg = log or self._log
        try:
            snap = _snapshot_workspace(task.cwd, _lg)
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（隔离失败必须退为只读）
            _lg(f"  ! 评审副本不可用（{type(exc).__name__}），仅只读核对")
            snap = None
        real_state = _git_state(task.cwd)
        executable = snap is not None
        toolsets = CAP.REVIEW_EXEC_TOOLSETS if executable else CAP.REVIEW_TOOLSETS
        marker = "[review:snapshot]" if executable else "[review:readonly]"
        task2 = _replace(task, cwd=snap if executable else task.cwd,
                         feedback=marker + "\n" + task.feedback)
        if not executable:
            _lg("  ! 无隔离副本：禁用执行工具与 repro 重放，仅只读评审")
            fresh_reason = fresh_reason or "快照不可用，切换只读新会话"
        res = self._inspect_act(task2, store=store, tracker=tracker, llm=llm,
                                _lg=_lg, toolsets=toolsets, model=model,
                                fresh_reason=fresh_reason)
        self._inspect_escape_check(task, store, real_state, snap, res, _lg)
        obj = self._inspect_judge_obj(res, _lg)
        floor = self._inspect_floor(task, store)
        res, obj, effort, shallow = self._inspect_effort_check(
            task2, res, obj, store=store, tracker=tracker, llm=llm,
            _lg=_lg, toolsets=toolsets, model=model,
            executable=executable, floor=floor)
        obj = {**obj, "auditor_model": res.model, "producer_model": producer_model}
        v = to_verdict(obj, gate=self.gate, round_no=0)
        # Repro 重放（在评审副本里；blocker/major 必须给 cmd）
        reps = _replay_issues(v, snap)
        v = _apply_repro(v, reps)
        v = _replace(v, effort={**effort, "repro": reps},
                     shallow=shallow)
        v = self._stamp_provenance(v, auditor=res.model, producer=producer_model)
        self._note_vague(v)
        return v, res.out

    # ── 内部 ──────────────────────────────────────────────
    @staticmethod
    def _stamp_provenance(v: Verdict, *, auditor: str, producer: str) -> Verdict:
        """把"谁判的、判的是谁写的"盖进裁决。`Verdict` 是 frozen，所以 replace。

        为什么由运行时盖而不是让模型自报：`inspect()` 走的是会话，模型输出里
        的 `auditor_model` 是它**抄提示词抄来的**——网关换了模型、降级、交接给
        新会话，它都不知道。只有 `AgentResult.model`（网关回报实际用了谁）算数。
        没有这一签，"终审跨家族"就无法事后核对：账本上只会写 `cross_family=False`，
        和一个真降级长得一模一样。
        """
        from dataclasses import replace

        from agent_stack.ops import checker as GATE
        aud = str(auditor or "")
        prod = str(producer or "")
        fam_a = GATE.model_family(aud) if aud else ""
        fam_p = GATE.model_family(prod) if prod else ""
        return replace(v, auditor_model=aud, producer_model=prod,
                       cross_family=bool(fam_a and fam_p and fam_a != fam_p))

    def _note_vague(self, v: Verdict) -> None:
        vague = v.vague
        if vague:
            self._log(f"  · 检查者给出 {len(vague)} 条无位置/无修复的缺陷，"
                      f"不进返工清单：{[x.what[:40] for x in vague[:2]]}")

# JSON 抽取只有一份实现：core.jsonx.find_json_object。会话输出可能在 JSON
# 前后带"我的判断如下"，配平截取正好处理；不做容错修复的口径不变。

