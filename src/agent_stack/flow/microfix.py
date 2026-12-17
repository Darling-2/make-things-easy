"""微修闸执行逻辑（B3-B，用户指令 D5 —— 聚合微修闸）。

地位与边界
----------
D5 的对象是 DeliveryEnvelope.files（设计附录：micro-fix 闸消费 envelope）。
倒三角聚合（assembling→merged_verify→final_review）在合并/复验中发现下级
交付缺陷时，本模块给出**程序可判**的分流：

  micro        → 上级经控制面就地自修（落账 microfixes.jsonl，挂点写 staging，
                 复验重跑一次）；
  substantive  → 一律打回 owning 子单元（CAS→revising + rework_round+1 +
                 派工信封重写 exec-rework-<n> + rework.bounced 事件）。

所有落账走黑板原子追加原语 ``bb._append_line``（blackboard.py:262，write→
flush→fsync；跨模块复用同包原语，blackboard 无公开 jsonl 追加口）。幂等纪律：
同 (merge_id, file) 只落一笔账（重放返回原记录 no-op）。

申辩通道（2026-11-21，Apex 规格书 §2.2 Rebuttal 落地）：substantive 打回
后 C 不是只能闷头改——它可以在自己 worktree 根写 ``REBUTTAL.md`` 申辩书
（B 只读不写，物理隔离不破），收割进 rebuttals.jsonl 账本后随下一轮缺陷包
进信封 materials：执行者 seed_feedback 与检查者材料（workstream.material
"上一轮审查意见及生产者修复/反驳的事实"）**同一份文本双方都读到**——
who-reads 双消费。复验全过 → 申辩记 accepted（缺陷撤回）；同缺陷反复 →
轮数耗尽前最后一轮自动升级为**僵局强制裁决轮**（rework.forced 事件，C
无条件执行 checker 建议——建议来自 verdict.issues[].fix，bounce 缺陷包
suggestion 字段透传）。

挂点纪律（任务书 §2 分区）：本模块只被 ``unit_runner._h_merged_verify``
在失败分类点调用（纯追加行）；不 import escalation（B3-A 并行工位未落地，
防跨工位依赖），跨子树缺陷只记 unresolved 留痕（round2 路由）。本模块自身
零模型调用——分类与配额全是确定性机器判据。
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import json
from pathlib import Path, PurePosixPath

from agent_stack.contracts import WorkstreamState
from agent_stack.flow.plan_check import norm_rel
from agent_stack.ports import clock as PCLOCK
from agent_stack.store.topic import StoreConflictError

__all__ = [
    "MICRO_MAX_LINES", "MICRO_MAX_HUNKS", "FORBIDDEN_PATHS",
    "classify", "apply_microfix", "bounce", "microfixed_files",
    "handle_failures", "write_fixes", "env_recheck",
    "REBUTTAL_FILE", "rebuttal_protocol", "harvest_rebuttal",
    "harvest_accepted",
]

#: 每处 ≤3 行（unified_diff 变更体行数口径，见 classify docstring）。
MICRO_MAX_LINES = 3
#: 每次聚合 ≤5 处（bump_round("micro_fix") 计数；limits 旋钮 micro_fix_quota
#: 的注册不在本工位文件清单内，先用常量钉死默认值——偏离登记）。
MICRO_MAX_HUNKS = 5
#: 禁触区前缀/键（D5 判据表：契约 pin / .git / verify_commands / contract/）。
FORBIDDEN_PATHS = ("verify_commands", ".git/", "contract/")

#: code 后缀集——与 unit_runner._role_of 的 code 分支逐字对齐
#: （unit_runner.py:1058-1062；不 import unit_runner 防环）。
_CODE_SUFFIXES = (".py", ".js", ".ts", ".sh", ".go", ".rs", ".c", ".java")

#: 账本文件名（挂黑板根，与 manifest.json / deliveries/ 同层）。
_LEDGER = "microfixes.jsonl"
#: 配额计数在 topic meta rounds 里的键。
QUOTA_ROUND_KEY = "micro_fix"
#: 申辩账本文件名（挂黑板根，与 microfixes.jsonl 同层）。
_REBUTTAL_LEDGER = "rebuttals.jsonl"
#: C 申辩书约定文件名（C 写在自己 worktree 根；B 只读——物理隔离纪律）。
REBUTTAL_FILE = "REBUTTAL.md"
#: 申辩书入库/入信封的文本上限（防弱模型长篇申辩淹没信封）。
REBUTTAL_MAX_CHARS = 600


def _now_ts() -> str:
    return PCLOCK.now().strftime("%Y-%m-%d %H:%M:%S")


def _ledger_path(bb) -> Path:
    return Path(bb.root) / _LEDGER


def _load_ledger(bb) -> list[dict]:
    """microfixes.jsonl 容错读（坏行跳过不丢历史——bb._read_lines 同纪律）。"""
    return bb._read_lines(_ledger_path(bb))


def _rebuttal_path(bb) -> Path:
    return Path(bb.root) / _REBUTTAL_LEDGER


def _load_rebuttals(bb) -> list[dict]:
    """rebuttals.jsonl 容错读（同 _load_ledger 纪律）。"""
    return bb._read_lines(_rebuttal_path(bb))


def rebuttal_protocol(round_no: int, forced: bool) -> str:
    """返工信封里的申辩协议文本（materials kind=rebuttal_protocol）。

    双消费实锤（who-reads）：本文本进信封 materials → 执行者 seed_feedback
    （unit_runner 反馈序列化）与检查者材料（workstream.material 的"上一轮
    审查意见及生产者修复/反驳的事实"节）——协议本身对双方可见，检查者知道
    自己是申辩的裁决者，不是只看代码。
    """
    head = f"返工申辩协议（第 {round_no} 轮）："
    if forced:
        return (head + "申辩轮数已尽，本轮为**僵局强制裁决轮**——"
                "无条件按缺陷包（含检查者建议）执行，不再受理申辩；"
                "本决定由系统记录在案（rework.forced）。")
    return (head + "如你认为上述缺陷判定有误（检查者误读/缺陷不存在/"
            "超出本单元目标），可在**你的工作区根目录**写 REBUTTAL.md"
            f"（≤{REBUTTAL_MAX_CHARS} 字：理由/证据/你建议的裁决），"
            "并对缺陷点仍按最佳判断处理，不要为迎合而做破坏性修改——"
            "检查者将据此裁决，申辩成立则缺陷撤回。REBUTTAL.md 保持"
            "未跟踪（不要 git add/commit）；每轮想申辩请编辑或重写该"
            "文件（内容不变视为陈旧，不再送达）。")


def harvest_rebuttal(ctx, unit_id: str, round_no: int,
                     outcome: str = "pending") -> dict:
    """收割 C 的申辩书（叶子 worktree 根 REBUTTAL.md）并档案化。

    物理隔离纪律：B（控制面）**只读** C 的 worktree——申辩书读取后原样
    留在原地（不删不改，删/改会破 §2.2 权限阶梯），陈旧内容由
    (unit_id, text_sha) 去重挡住：同一内容只档案化一次（fresh=True），
    重读返回 fresh=False 不再送达缺陷包。

    outcome="pending"（merged_verify 失败时收割，随缺陷包送达检查者裁决）
    / "accepted"（复验全过后收割——缺陷撤回，申辩胜出；同文本此前若记为
    pending 则补记 accepted + rework.rebuttal.accepted 事件）。

    返回 {"found", "fresh", "text", "round", "outcome",
    "accepted_recorded"}。
    """
    store, bb = ctx.store, ctx.bb
    uid = str(unit_id or "")
    rows = store.load_workstreams(ctx.unit)
    row = next((w for w in rows if str(w.unit_id or "") == uid), None)
    if row is None:  # 兜底：merged_verify 失败项给 ws id（与 bounce 同款）
        row = next((w for w in rows if str(w.id or "") == uid), None)
    wt = str(row.worktree or "") if row is not None else ""
    text = ""
    if wt and Path(wt).is_dir():
        try:
            text = (Path(wt) / REBUTTAL_FILE).read_text(encoding="utf-8")
        except (OSError, ValueError):  # noqa: swallow（读不到=没有申辩书，按未申辩处理）
            text = ""
    text = str(text or "").strip()
    if not text:
        return {"found": False, "fresh": False, "text": "",
                "round": int(round_no or 0), "outcome": str(outcome),
                "accepted_recorded": False}
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    prior = [r for r in _load_rebuttals(bb)
             if str(r.get("unit_id") or "") == uid
             and str(r.get("text_sha") or "") == sha]
    accepted_recorded = False
    if str(outcome) == "accepted" and prior \
            and not any(str(r.get("outcome") or "") == "accepted"
                        for r in prior):
        rec = {"unit_id": uid, "round": int(round_no or 0),
               "text_sha": sha, "text": text[:REBUTTAL_MAX_CHARS],
               "outcome": "accepted", "ts": _now_ts()}
        bb._append_line(_rebuttal_path(bb), rec)
        store.append_event(ctx.unit, {
            "event": "rework.rebuttal.accepted", "unit_id": uid,
            "round": int(round_no or 0), "text_sha": sha[:12]})
        accepted_recorded = True
    fresh = not prior
    if fresh:
        rec = {"unit_id": uid, "round": int(round_no or 0),
               "text_sha": sha, "text": text[:REBUTTAL_MAX_CHARS],
               "outcome": str(outcome), "ts": _now_ts()}
        bb._append_line(_rebuttal_path(bb), rec)
        store.append_event(ctx.unit, {
            "event": "rework.rebuttal", "unit_id": uid,
            "round": int(round_no or 0), "outcome": str(outcome),
            "text_sha": sha[:12]})
    return {"found": True, "fresh": fresh, "text": text[:REBUTTAL_MAX_CHARS],
            "round": int(round_no or 0), "outcome": str(outcome),
            "accepted_recorded": accepted_recorded}


def harvest_accepted(ctx) -> int:
    """merged_verify 全过后收割胜出申辩（unit_runner 复验通过点调用）。

    对全部 succeeded 叶子扫 REBUTTAL.md：found 且同文本此前记为 pending
    → 补记 outcome=accepted（申辩胜出=缺陷撤回）。返回本次新记 accepted
    的笔数（纯观测值，调用点不分支）。
    """
    store = ctx.store
    rows = store.load_workstreams(ctx.unit)
    n = 0
    for w in rows:
        if str(w.state) != WorkstreamState.SUCCEEDED.value:
            continue
        uid = str(w.unit_id or "")
        if not uid:
            continue
        r = harvest_rebuttal(ctx, uid, int(w.rework_round or 0),
                             outcome="accepted")
        if r.get("accepted_recorded"):
            n += 1
    return n


def _changed_lines(old_text: str, new_text: str) -> int:
    """unified_diff 变更体行数：'+'/'-' 行计数（---/+++ 表头与 @@ 不算）。"""
    if old_text == new_text:
        return 0
    n = 0
    for ln in difflib.unified_diff(old_text.splitlines(),
                                   new_text.splitlines(), lineterm=""):
        if ln.startswith(("+", "-")) and not ln.startswith(("---", "+++")):
            n += 1
    return n


def _diff_text(old_text: str, new_text: str) -> str:
    return "\n".join(difflib.unified_diff(old_text.splitlines(),
                                          new_text.splitlines(), lineterm=""))


def _is_code(path: str) -> bool:
    return str(path or "").lower().endswith(_CODE_SUFFIXES)


def _path_escape(path: str) -> bool:
    """路径逃逸判据（D3，独立负向）：绝对路径 / 含 .. 段 / 反斜杠 / 空。

    对齐 plan_check.py:805-813 的 write_set.path_escape 同款口径——**原文**
    先查前导 `/`（norm_rel 会剥掉它，"/etc/passwd" 归一后看起来像合法仓库
    路径），再经 norm_rel 后**按段**查 ".."（norm_rel 不解析 ..，"docs/../x"
    的中段越界必须按段拦）；反斜杠按 validate_envelope 路径三态口径直接拒
    （win 分隔符注入）。空路径 fail-closed 也算逃逸（账本 file 键不许为空）。
    """
    s = str(path or "").strip()
    if not s or "\\" in s or s.startswith("/"):
        return True
    return ".." in norm_rel(s).split("/")


def _sig_lines(text: str) -> list[str]:
    """显著行序列：非空、非注释（strip 后以 # 开头算注释）、strip 后的行。"""
    out: list[str] = []
    for ln in text.splitlines():
        s = ln.strip()
        if s and not s.startswith("#"):
            out.append(s)
    return out


def _code_neutral(path: str, old_text: str, new_text: str) -> bool:
    """code 文件的 micro 钉死口径（见 classify docstring）：
    显著行序列全等 ∧（.py 额外）AST 逐字节全等（解析失败即拒）。"""
    if _sig_lines(old_text) != _sig_lines(new_text):
        return False
    if str(path or "").lower().endswith(".py"):
        try:
            return ast.dump(ast.parse(old_text)) == ast.dump(ast.parse(new_text))
        except SyntaxError:  # noqa: 无法证明中性 → 拒（宁保守）
            return False
        except ValueError:  # noqa: 源码含 null 字节等不可解析输入
            return False
    return True


def classify(file_path: str, old_text: str, new_text: str) -> tuple[str, list[str]]:
    """D5 分类闸：→ ("micro"|"substantive", violations)。

    违规码逐条收集（不是只报第一条）：``path_escape`` / ``over_lines`` /
    ``forbidden_path`` / ``semantic_change`` / ``new_file`` / ``not_text``
    （``over_quota`` 不在此——配额由 apply_microfix 查）。返回 ("micro", [])
    当且仅当 violations 为空。

    判据口径（D5 判据表逐字 + 本工位钉死补充；比直觉保守——机器判据必须
    无歧义，宁可多打回，争议交 checker 仲裁）：

    - path_escape（D3 独立负向）：路径逃逸——绝对路径（前导 /）/ 含 ".." 段
      （../ 与 docs/../ 中段）/ 反斜杠 / 空路径 → substantive。口径见
      _path_escape（plan_check.py:805-813 同款 + validate_envelope 三态）。
    - forbidden_path：file_path 以 FORBIDDEN_PATHS 任一前缀开头，或路径
      含 ".git"（任何位置，含 .gitignore 一类名字——禁触区从严）。
    - new_file：old_text 为空（新增文件一律 substantive——D5"不新增"）。
    - not_text：old/new 任一含 \\x00（二进制）→ substantive。
    - over_lines：difflib.unified_diff 的 +/- 体行数 > MICRO_MAX_LINES(3)。
      **口径示例**：修改一行 = 1 删 + 1 增 = 2 体行（可过）；改两行 = 4 > 3
      即拒；纯增/删 ≤3 行可过。这是"统计变更行数"的从严实现。
    - semantic_change（code 文件钉死口径）：micro 只允许**注释行（strip 后
      以 # 开头的行）增删改 + 空白/行尾变更**。机器判据 = 显著行序列全等
      （非空非注释行 strip 后逐行全等——注释出/入代码行都会改变序列 → 拒）
      ∧ 对 .py 额外要求 ``ast.dump(ast.parse(old)) == ast.dump(ast.parse(new))``
      （AST 逐字节全等：标识符改名、字符串字面量改值都会改变 dump → 拒；
      任一侧解析失败 → 拒，无法证明中性）。非 .py 的 code 后缀（js/sh/go…）
      只做显著行判据（无通用 AST）。doc/data/config/md：行内文本变更允许
      （只受行数/禁触/二进制闸约束）。
    """
    fp = str(file_path or "")
    old_text = str(old_text or "")
    new_text = str(new_text or "")
    violations: list[str] = []
    if _path_escape(fp):
        violations.append("path_escape")
    if any(fp.startswith(p) for p in FORBIDDEN_PATHS) or ".git" in fp:
        violations.append("forbidden_path")
    if not old_text:
        violations.append("new_file")
    if "\x00" in old_text or "\x00" in new_text:
        violations.append("not_text")
    if _changed_lines(old_text, new_text) > MICRO_MAX_LINES:
        violations.append("over_lines")
    if _is_code(fp) and not _code_neutral(fp, old_text, new_text):
        violations.append("semantic_change")
    if violations:
        return "substantive", violations
    return "micro", []


def apply_microfix(ctx, merge_id: str, unit_id: str, file_path: str,
                   old_text: str, new_text: str, reason: str = "") -> dict:
    """全闸过 → 落账 microfixes.jsonl + microfix.applied 事件；**不写工作区**。

    钉死：本函数只落账 + 算 sha；staging 写入由挂点用返回值经 write_fixes
    执行（工作区写权在控制面挂点）。顺序：**路径逃逸闸**（D3：绝对/..段/
    反斜杠/空路径直接拒不写账——账本层独立于 write_fixes 的落盘防线）→
    classify（违规→拒绝不写账）→ 账幂等（同 (merge_id, file) 已在账 →
    no-op 返回原记录，不占配额）→ 配额（bump_round 前读当前轮数
    ≥ MICRO_MAX_HUNKS → over_quota 拒）→ bump_round("micro_fix") →
    原子追加账行 → 事件。

    返回：{"applied": True, "after_sha": …, "lines": …, "round": …,
    "idempotent": bool} 或 {"applied": False, "violations": […]}。
    """
    bb = ctx.bb
    if _path_escape(str(file_path or "")):
        return {"applied": False, "violations": ["path_escape"]}
    verdict, violations = classify(file_path, old_text, new_text)
    if verdict != "micro":
        return {"applied": False, "violations": violations}
    key_file = str(file_path)
    key_merge = str(merge_id)
    for r in _load_ledger(bb):
        if str(r.get("merge_id") or "") == key_merge \
                and str(r.get("file") or "") == key_file:
            return {"applied": True, "idempotent": True,
                    "after_sha": str(r.get("after_sha") or ""),
                    "round": int(r.get("round") or 0),
                    "lines": int(r.get("lines") or 0), "record": r}
    cur = int((ctx.store.load(ctx.unit).rounds or {}).get(QUOTA_ROUND_KEY, 0))
    if cur >= MICRO_MAX_HUNKS:
        return {"applied": False, "violations": ["over_quota"]}
    n = ctx.store.bump_round(ctx.unit, QUOTA_ROUND_KEY)
    before = hashlib.sha256(str(old_text).encode("utf-8")).hexdigest()
    after = hashlib.sha256(str(new_text).encode("utf-8")).hexdigest()
    lines = _changed_lines(old_text, new_text)
    row = {
        "merge_id": key_merge, "unit_id": str(unit_id), "file": key_file,
        "before_sha": before, "after_sha": after, "lines": lines,
        "diff_hunk": _diff_text(old_text, new_text)[:400],
        "reason": str(reason or "")[:200], "round": n, "by": "controller",
        "ts": _now_ts(),
    }
    bb._append_line(_ledger_path(bb), row)  # noqa: 黑板原子追加原语（同包控制面）
    ctx.store.append_event(ctx.unit, {
        "event": "microfix.applied", "merge_id": key_merge,
        "unit_id": str(unit_id), "file": key_file, "round": n,
        "lines": lines, "after_sha": after})
    return {"applied": True, "after_sha": after, "lines": lines,
            "round": n, "idempotent": False}


def bounce(ctx, unit_id: str, defect: dict) -> dict:
    """打回 owning 子单元（D5 substantive 路径）。

    序列（信封先行，CAS 是提交点——信封是幂等键文件，写了没用无害；
    CAS 之后才发现信封写不了才是"revising 却没有指令"的坏半态）：
    1) 按 unit_id 找 ws 行（找不到按 ws id 兜底——merged_verify 失败项的
       id 就是 ws id）；无行 → 拒（{"bounced": False, "why":…}）；
       终态（blocked/stalled/cancelled，见 D4 闸注释）→ 拒不复活
       （{"bounced": False, "reason": "terminal"}）；空 write_set → 拒。
    2) write_dispatch(role=executor, dispatch_id=exec-rework-<n>)，缺陷包
       where/category/issue 注记进 materials；
    3) transition_workstream CAS(当前态→revising，expected=读到的当前态；
       冲突 → {"bounced": False, "why": "cas_conflict"})；
    4) update_workstream(rework_round=旧+1)；
    5) 事件 rework.bounced（带 where/category/issue）。
    返回 {"bounced": True, "round": n, "ws": …}。
    """
    store, unit, bb = ctx.store, ctx.unit, ctx.bb
    uid = str(unit_id or "")
    rows = store.load_workstreams(unit)
    row = next((w for w in rows if str(w.unit_id or "") == uid), None)
    if row is None:  # 兜底：merged_verify 失败项给的是 ws id
        row = next((w for w in rows if str(w.id or "") == uid), None)
    if row is None:
        return {"bounced": False, "why": "no_workstream", "unit_id": uid}
    ws_id = str(row.id or "")
    target = uid or ws_id
    # D4（独立负向）：终态不可复活——判死/取消的 ws 不 CAS、不写信封、
    # 不计 rework。terminal() 含 succeeded（enums.py:204-206），而 succeeded
    # 是 D5 substantive 打回的**合法起点**（merged_verify 只验 succeeded
    # 叶子；REVISING 语义="吃了检查意见在改"）——故终态闸排除 succeeded，
    # 封 blocked/stalled/cancelled 三态复活（与 explorer 耗尽取消语义一致）。
    if str(row.state) in WorkstreamState.terminal() \
            and str(row.state) != WorkstreamState.SUCCEEDED.value:
        return {"bounced": False, "reason": "terminal"}
    if not [str(x) for x in (row.write_set or [])]:
        return {"bounced": False, "why": "empty_write_set", "unit_id": target}
    from agent_stack import limits
    _max_rounds = int(limits.load()["pipeline"]["max_rework"])
    n = int(row.rework_round or 0) + 1
    if n > _max_rounds:
        return {"bounced": False, "reason": "rework_exhausted"}
    # 僵局裁决（Apex §2.2）：最后一轮（n == max_rework）= 强制裁决轮——
    # 申辩轮数已尽，C 无条件执行检查者决定。max_rework 本身就是轮次上限
    # 旋钮（RANGE 1-20，owner 预设 5），不另设 knob 免四表同步；耗尽仍拒
    # （rework_exhausted → unresolved → tail 如实记账，不伪造强制成功）。
    forced = n >= _max_rounds
    d = dict(defect or {})
    where = str(d.get("where") or ",".join(
        str(x) for x in (row.write_set or [])))[:200]
    category = str(d.get("category") or "")[:80]
    issue = str(d.get("issue") or "")[:400]
    _materials: list = [{"kind": "rework_defect", "where": where,
                         "category": category, "issue": issue,
                         "merge_id": str(d.get("merge_id") or ""),
                         "defects": list(d.get("defects") or [])}]
    # checker 建议透传（Apex Modify_Request 的 suggestion 字段）：verdict
    # issues[].fix 的具体改法，强制轮 C 无条件落实的就是它。
    _sug = str(d.get("suggestion") or "").strip()
    if _sug:
        _materials.append({"kind": "checker_suggestion",
                           "text": _sug[:400]})
    # C 上一轮申辩随包回送（harvest_rebuttal 收割的 fresh 文本）——检查者
    # 材料与执行者 seed_feedback 同见，裁决有据。
    _rbt = str(d.get("rebuttal") or "").strip()
    if _rbt:
        _materials.append({"kind": "rebuttal",
                           "round": int(row.rework_round or 0),
                           "text": _rbt[:REBUTTAL_MAX_CHARS]})
    _materials.append({"kind": "rebuttal_protocol", "forced": forced,
                       "text": rebuttal_protocol(n, forced)})
    rec = {
        "dispatch_id": f"exec-rework-{n}", "unit_id": target,
        "role": "executor", "permissions": "executor",
        "root_goal": str(store.load(unit).goal or ""),
        "chain_digest_refs": [],
        "contract_pins": dict(row.contract_pins or {}),
        "skeleton_version": 0,
        "write_set": [str(x) for x in (row.write_set or [])],
        "materials": _materials,
        "created_seq": 0,
    }
    try:
        bb.write_dispatch(rec)
    except Exception as exc:  # noqa: BLE001  # noqa: fail-closed：信封写不了不碰状态
        return {"bounced": False, "why": f"dispatch:{type(exc).__name__}: {exc}"[:160],
                "unit_id": target}
    try:
        store.transition_workstream(unit, ws_id, str(row.state),
                                    WorkstreamState.REVISING.value)
    except StoreConflictError as exc:
        return {"bounced": False, "why": "cas_conflict",
                "detail": str(exc)[:160], "unit_id": target}
    store.update_workstream(unit, ws_id, rework_round=n)
    store.append_event(unit, {"event": "rework.bounced", "unit_id": target,
                              "ws": ws_id, "round": n, "where": where,
                              "category": category, "issue": issue})
    if forced:
        store.append_event(unit, {"event": "rework.forced", "unit_id": target,
                                  "ws": ws_id, "round": n, "where": where,
                                  "issue": issue})
    return {"bounced": True, "round": n, "ws": ws_id, "forced": forced}


def microfixed_files(bb) -> list[str]:
    """终审材料标记源：本黑板 microfixes.jsonl 涉及文件清单（去重排序）。"""
    seen: list[str] = []
    for r in _load_ledger(bb):
        f = str(r.get("file") or "")
        if f and f not in seen:
            seen.append(f)
    return sorted(seen)


def handle_failures(ctx, ws_root, *, failures=None, env_failures=None) -> dict:
    """挂点编排（unit_runner._h_merged_verify 失败分类点调用）。

    输入：``failures`` = merged_verify.run 的失败项 [{id, detail}]（verify
    命令失败，**不可归因到具体文件 diff**——无确定性修法，一律 substantive
    打回 owning ws）；``env_failures`` = 交付包 sha 复验失败项
    [{unit_id, path, why}]（文件级可归因——以 owning ws 的 worktree 原件为
    还原源做 classify，micro 落账返回 fixes 交挂点写 staging，substantive
    打回）。

    merge_id = "<unit>@rev<当前 rev>"：同一次聚合窗口内 rev 不变 → 幂等键
    稳定；跨子树（unit_id 无 ws 行，如子容器交付）与无归属失败项只记
    unresolved 留痕（round2 路由），不 import escalation。
    返回 {"merge_id", "fixes": [{unit_id, path, new_text, after_sha}],
    "bounced": [{unit_id, round}], "unresolved": […]}。
    """
    store, unit = ctx.store, ctx.unit
    failures = list(failures or [])
    env_failures = list(env_failures or [])
    merge_id = f"{unit}@rev{int(getattr(store.load(unit), 'rev', 0) or 0)}"
    rows = store.load_workstreams(unit)
    by_unit = {str(w.unit_id): w for w in rows if str(w.unit_id or "")}
    by_id = {str(w.id): w for w in rows if str(w.id or "")}
    fixes: list[dict] = []
    bounced: list[dict] = []
    unresolved: list[dict] = []
    rework: dict[str, list[dict]] = {}
    root = Path(ws_root)

    for e in env_failures:
        uid = str(e.get("unit_id") or "")
        path = str(e.get("path") or "")
        if not path:
            continue
        row = by_unit.get(uid)
        if row is None:
            unresolved.append({"unit_id": uid, "path": path,
                               "why": "无归属 ws 行（跨子树，round2 路由）"})
            continue
        try:
            new_text = (Path(str(row.worktree or "")) / path) \
                .read_text(encoding="utf-8")
        except (OSError, ValueError):
            new_text = None
        try:
            old_text = (root / path).read_text(encoding="utf-8")
        except (OSError, ValueError):
            old_text = ""
        verdict, violations = (("substantive", ["restore_source_missing"])
                               if new_text is None
                               else classify(path, old_text, new_text))
        applied = False
        if verdict == "micro":
            r = apply_microfix(ctx, merge_id, uid, path, old_text, new_text,
                               reason=str(e.get("why") or ""))
            if r.get("applied"):
                fixes.append({"unit_id": uid, "path": path,
                              "new_text": new_text,
                              "after_sha": r.get("after_sha")})
                applied = True
        if not applied:
            rework.setdefault(uid, []).append({
                "where": path, "category": "envelope_sha_mismatch",
                "issue": str(e.get("why") or ""), "violations": violations})

    for f in failures:
        wid = str(f.get("id") or "")
        row = by_id.get(wid) or by_unit.get(wid)
        if row is None:
            unresolved.append({"unit_id": wid,
                               "why": "无归属 ws 行（round2 路由）"})
            continue
        target = str(row.unit_id or row.id)
        rework.setdefault(target, []).append({
            "where": ",".join(str(x) for x in (row.write_set or [])),
            "category": "merged_verify_command",
            "issue": str(f.get("detail") or "")[:400]})

    for target, defects in sorted(rework.items()):
        row = by_unit.get(target) or by_id.get(target)
        if row is not None and row.state == WorkstreamState.REVISING.value \
                and row.rework_round:
            try:
                prev = ctx.bb.read_dispatch(str(row.unit_id or row.id),
                                            f"exec-rework-{row.rework_round}")
                want = json.dumps(defects, sort_keys=True, ensure_ascii=False)
                if any(isinstance(m, dict) and m.get("merge_id") == merge_id
                       and json.dumps(m.get("defects") or [], sort_keys=True,
                                      ensure_ascii=False) == want
                       for m in prev.get("materials") or []):
                    bounced.append({"unit_id": target,
                                    "round": int(row.rework_round),
                                    "idempotent": True})
                    continue
            except RuntimeError:  # noqa: swallow（派发账缺失=按新缺陷重打回，bounce 重建信封）
                pass
        # 申辩收割（Apex §2.2 Rebuttal）：打回前先读 C 的 REBUTTAL.md——
        # fresh 文本随缺陷包进信封（检查者材料与执行者同见，裁决有据）；
        # 陈旧内容（同 sha 已档案化）不再送达。row 缺失（无归属）跳过收割。
        _rbt = ""
        if row is not None:
            _hr = harvest_rebuttal(ctx, target, int(row.rework_round or 0))
            if _hr.get("fresh") and _hr.get("found") \
                    and _hr.get("outcome") == "pending":
                _rbt = str(_hr.get("text") or "")
        b = bounce(ctx, target, {
            "where": ",".join(d["where"] for d in defects),
            "category": defects[0]["category"],
            "issue": "\n".join(d["issue"] for d in defects),
            "rebuttal": _rbt,
            "merge_id": merge_id, "defects": defects})
        if b.get("bounced"):
            bounced.append({"unit_id": target, "round": b.get("round")})
        else:
            unresolved.append({"unit_id": target,
                               "why": str(b.get("why") or b.get("reason")
                                          or "bounce_failed")})

    store.append_event(unit, {"event": "microfix.gate", "merge_id": merge_id,
                              "mv": len(failures), "env": len(env_failures),
                              "fixed": [x["path"] for x in fixes][:8],
                              "bounced": [x["unit_id"] for x in bounced][:8],
                              "unresolved": len(unresolved)})
    return {"merge_id": merge_id, "fixes": fixes, "bounced": bounced,
            "unresolved": unresolved}


def write_fixes(ws_root, fixes) -> list[str]:
    """挂点专用 staging 写入：把 apply_microfix 通过的修复写到合并工作区。

    apply_microfix 本体不写工作区（钉死）；写权在控制面挂点——本函数是
    挂点调用的落盘助手。逐条路径防御（绝对/..逃逸拒），写失败逐条跳过
    （fail-honest：该文件不修，交还既有复验/打回路径）。返回已写路径。
    """
    root = Path(ws_root)
    done: list[str] = []
    for fx in list(fixes or []):
        raw = str(fx.get("path") or "")
        pp = PurePosixPath(raw)
        if not raw or pp.is_absolute() or ".." in pp.parts:
            continue
        try:
            p = root / raw
            p.parent.mkdir(parents=True, exist_ok=True)
            # **必须写字节**：`write_text` 在 Windows 会把 \n 翻成 \r\n，
            # 于是"还原成交付原件"后的 sha256 永远对不上期望值，env_recheck
            # 每轮都判不符 → 无限返工。交付校验以字节为准，写入也必须以字节为准。
            p.write_bytes(str(fx.get("new_text") or "").encode("utf-8"))
            done.append(raw)
        except (OSError, ValueError):  # noqa: swallow（写失败=本轮不修，如实）
            continue
    return done


def env_recheck(ctx, ws_root, env_failures) -> bool:
    """微修后交付包复验：对每个 sha 不符缺陷文件按**交付包期望 sha**（不许
    自报——read_delivery 后逐个对合并工作区重算）复核；全部相符 → True。"""
    bb = ctx.bb
    root = Path(ws_root)
    for e in list(env_failures or []):
        uid = str(e.get("unit_id") or "")
        path = str(e.get("path") or "")
        if not path or _path_escape(path):  # noqa: D3 同款口径——逃逸路径不算"在包内"
            return False
        try:
            env = bb.read_delivery(uid)
        except Exception:  # noqa: BLE001  # noqa: 交付包读不到 → 复验不过
            return False
        want = ""
        for f in (env.get("files") or []):
            if str(f.get("path") or "") == path:
                want = str(f.get("sha256") or "")
        if not want:
            return False
        try:
            data = (root / path).read_bytes()
        except OSError:
            return False
        if hashlib.sha256(data).hexdigest() != want:
            return False
    return True
