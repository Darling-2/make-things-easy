"""终审 —— 一个**更高 rank** 的检查者，带只读工具，完整复核。

用户的要求：
「通过后，进行最后的审查，另一个高rank的检查者去完整检查提交的内容，
有问题打回给出问题，意见等等。没问题结束topic。」

为什么与工作流内的检查不同
------------------------
| | 工作流检查 | 终审 |
|---|---|---|
| 看什么 | 一个部分的产物 | 整个 topic 的全部改动 |
| 有工具 | 无 | 只读（file/web/search） |
| 判什么 | 产物对不对 | 放进整个系统会不会坏事 |
| 选谁 | `gate=execute` 档 | `gate=final` 档（更高 rank） |

**必须有只读工具**。v2 的终审没有工具，于是它只能看材料，判"未见冲突"——
而实测形态是新增函数与已有模块重名，它查不了。给它 `file/web/search`
（不含 terminal）就够核对事实，又不会让它去改东西。

**打回给谁**：终审发现问题时，回给**汇总者**，不直接回各个工作流。
理由是终审看到的是整体，它判断不了"这个矛盾是哪个部分引入的"；
让汇总者去定位并修，比让终审猜一个 workstream id 准确。
汇总者修不了才会走 `rework` 清单回到具体工作流。
"""

from __future__ import annotations

from dataclasses import dataclass, field, is_dataclass, replace as _replace
from pathlib import Path

from agent_stack.contracts import ReviewGate, Verdict, VerdictKind
# 确定性卫生档案（重复/零引用/文档失效）：终审的模型判断再强，
# 也强不过"有人已经把机器扫出的事实摆到桌上"。
from agent_stack.ops import hygiene as HY
from agent_stack.runtime import shutdown as SHUTDOWN
from agent_stack.store.topic import TopicStore


@dataclass
class FinalResult:
    passed: bool = False
    verdict: Verdict = field(default_factory=Verdict)
    raw: str = ""
    note: str = ""
    #: **是我们自己要收工**：终审会话没起或被打断。runner 靠它决定
    #: 不烧 `final_rounds`、也不把它记成"上游不可用"。
    stopped: bool = False
    #: 会话**跑了、答了，但答的不是裁决**（`raw` 非空 + 没解析出 verdict）。
    #: 这段坏回答此刻正躺在那条会话的历史里，下一轮续它就是照着抄一遍。
    #: 判"要不要换会话"用这一格，不按 `reasons` 的中文措辞猜：措辞一改
    unparseable: bool = False
    #: 评审两次都不达深度下限（V5-D3）：不合格的是评审者——不烧轮次、
    #: 不打回，runner 换裁判重试；连续 2 轮转人工。
    shallow: bool = False


def _workspace_diff(workspace: Path, merged: list[str],
                    max_chars: int = 12000) -> str:
    """取工作区 git diff 的结构化摘要。每文件截前 40 行，总截 max_chars。"""
    from agent_stack.ports import gitcmd as GITCMD
    if not (workspace / ".git").is_dir():
        return ""
    try:
        base = GITCMD.run(["merge-base", "HEAD", "main"],
                          cwd=workspace, timeout=10)
        base_ref = base.out.strip() if base.rc == 0 and base.out.strip() else "HEAD~1"
        r = GITCMD.run(["diff", f"{base_ref}..HEAD", "--"],
                       cwd=workspace, timeout=15)
        if r.rc != 0 or not r.out.strip():
            return ""
        lines = r.out.strip().splitlines()
        # 按文件分段，每文件截前 40 行
        chunks: list[str] = []
        cur: list[str] = []
        total = 0
        for ln in lines:
            if ln.startswith("diff --git"):
                if cur:
                    chunks.append("\n".join(cur[:42]))
                    total += min(len(cur), 42)
                cur = [ln]
            else:
                cur.append(ln)
        if cur:
            chunks.append("\n".join(cur[:42]))
            total += min(len(cur), 42)
        if total > max_chars // 40:
            # 太长就只保留每个文件的前 15 行
            chunks = [c.split("\n")[:17] for c in
                      "\n---\n".join(chunks).split("\n---\n")]
            chunks = ["\n".join(c) for c in chunks]
        result = "\n---\n".join(chunks)
        return result[:max_chars]
    except Exception:  # noqa: BLE001  # noqa: swallow（diff 读不到：终审退回"自己读文件"模式）
        return ""


def _delivery_contract_section(delivery: dict) -> str:
    """把交付契约（需求逐条 + 验收命令/评分/模拟用户/外部联系）渲染成材料段。"""
    reqs = delivery.get("requirements") or []
    lines = ["# 交付契约（终审必须逐条核对，不能只看文件存在）"]
    proj = delivery.get("project") or {}
    if proj:
        lines.append(f"- 项目：{proj.get('name')} @ {proj.get('root')}")
    if delivery.get("open_ended"):
        lines.append("- 开放性目标：需要判断是否真的达成现实结果，不只检查是否写了文件")
    if delivery.get("requires_sources"):
        lines.append("- 发现切片：需要项目身份卡 + 多来源外部基线 + 汇总")
    for r in reqs:
        lines.append(f"- [{r.get('priority')}/{r.get('req_class')}] "
                     f"{r.get('id')}: {r.get('text')}")
        if r.get("cmd"):
            lines.append(f"  验收命令：`{r.get('cmd')}`"
                         f"（expect_rc={r.get('expect_rc', 0)}"
                         + (f"，输出须匹配 /{r.get('expect_pattern')}/"
                            if r.get("expect_pattern") else "") + "）")
        if r.get("req_class") == "model":
            lines.append(f"  评分维度：{r.get('rubric') or []}"
                         f"（阈值 {r.get('threshold')}）")
        if r.get("req_class") == "simulated_user":
            lines.append(f"  模拟用户：{r.get('persona')}")
            for s in r.get("steps") or []:
                lines.append(f"  走查步骤：{s}")
            for a in r.get("assertions") or []:
                lines.append(f"  断言：{a}")
        if r.get("req_class") == "external_contact":
            lines.append(f"  外部联系：必须已获用户批准，至少 "
                         f"{r.get('min_evidence')} 条可核记录")
    lines.append("任何一条没有证据、或报告只是在说'应该可以'，都判 reject。")
    return "\n".join(lines)


def build_material(*, topic: str, goal: str, workspace: Path,
                   report: str = "", results: list | None = None,
                   merged: list[str] | None = None,
                   human_note: str = "",
                   delivery: dict | None = None,
                   features: str = "") -> str:
    """终审看到的材料。**要自足**，但也不能把整个仓库塞进去。

    取舍：给"改动清单 + **结构化 diff** + 汇总报告 + 各部分结论"。
    不给完整仓库——终审有 `file` 工具，需要时可以自己去读，
    而把仓库塞进提示词会让它把注意力花在无关文件上。

    V5-D3 升级：加入 **git diff 结构化摘要**。原来终审只拿到"改了哪些文件"
    的清单，每个文件的内容要自己用 file 工具去读——实测 611 个会话中位
    2 次工具调用，大部分预算花在"发现改了什么"，留给"分析改得好不好"的很少。
    现在把 diff 直接给终审，让它把预算花在分析上。
    """
    parts = [
        f"# topic\n{topic}",
        f"# 目标\n{goal}",
        f"# 工作目录\n{workspace}",
        "# 本次合并进主线的文件\n" +
        ("\n".join(f"- {x}" for x in (merged or [])) or "（未记录）"),
    ]
    # git diff 结构化摘要：让终审零成本看到"改了什么"
    diff_text = _workspace_diff(workspace, merged or [])
    if diff_text:
        parts.append("# 代码变更 diff（已合并进主线的改动）\n" + diff_text)
    # 确定性卫生档案：逐字重复/零引用/文档失效，机器扫的。验收四标准里的"代码质量/测试有效性/基建复用"先用确定性的方式给足证据——终审判 accept
    # 时就是替这些事实背书，看见了才有资格放行。
    hyg = HY.workspace_section(workspace)
    if hyg:
        parts.append(hyg)
    # 功能账本（v6.24）：跨会话的交付真相。终审必须核对"报告说完成"
    # 与"账本说 passing"是否一致；blocked/cancelled 必须在报告里有说明。
    if features:
        parts.append(features)
    if results:
        from agent_stack.agents.assembler import summarize_parts
        parts.append("# 各部分结论\n" +
                     summarize_parts([r.to_dict() if hasattr(r, "to_dict") else r
                                      for r in results]))
    if delivery:
        parts.append(_delivery_contract_section(delivery))
    if report:
        parts.append(f"# 汇总报告\n{report[:8000]}")
    if human_note:
        # 人的话放在终审的五条判据**之前**：它是"必须核对"的清单，不是
        # 参考资料。放在最后会被当成又一段背景，而人写这句话正是因为
        # 他不相信前面那些材料。
        parts.append("# 人工介入：必须逐条核对，核不过一律 reject\n"
                     + human_note[:4000])
    parts.append(
        "\n# 终审要回答的六件事（这是全套闸门里最严的一道）\n"
        "1. 整体是否自洽（各部分之间有没有互相矛盾的说法）\n"
        "2. 有没有把**没验证**的东西当成已验证的写进结论\n"
        "3. 合并会不会破坏现有能力（有没有碰不该碰的东西）\n"
        "4. 有没有**已知但没修**的缺陷被留在这里（含上面「确定性卫生扫描」"
        "点名的事项：放行要在 reasons 里说清为什么，没看到就是失职）\n"
        "5. 有没有重复实现已有能力的代码、零断言的摆设测试、没清理的旧实现/\n"
        "   无证据兜底、散落的硬编码，或代码已变而文档没跟上的过期说明"
        "（重复记 duplication、该复用没复用记 reuse——它们不爆炸，但让下一轮变贵）\n"
        "6. 只有上面五条全部干净才 accept。**存疑一律 revise**——"
        "这一道判错的方向只有一个：放过。\n\n"
        "# 你可以做的事\n"
        "- 读仓库里的任何文件来核对事实（这个函数到底存不存在、这行配置对不对）\n"
        "- 查网页核对 API/参数\n"
        "- 在**评审副本**里跑命令验证（测试、只读检查、端到端复现）——"
        "副本与真实工作区隔离，真实工作区物理只读\n"
        "- **不能改真实工作区的任何东西**；验收命令要核的是产物，不是改系统\n\n"
        "# 输出\n"
        "只输出 JSON（字段口径与 ops/checker.py 的 GATE_SCHEMA 一致；"
        "终审用 pass|reject 词汇）：\n"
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


def _producer_models(producer_model: str,
                     producer_models: list[str] | None) -> tuple[str, list[str]]:
    """汇总去重后的生产者模型列表，并选出代表模型（显式指定优先）。"""
    models = sorted({m for m in (list(producer_models or [])
                                 + [producer_model]) if m})
    rep = producer_model or (models[0] if models else "")
    return rep, models


def _excluded_families(models: list[str], exclude_auditor: str,
                       log) -> list[str]:
    """生产者家族 + 上一轮答不出裁决的坏裁判家族（换会话连带排除整个家族）。"""
    from agent_stack.ops import checker as GATE
    fams = sorted({f for f in (GATE.model_family(m) for m in models) if f})
    # 上一位答不出裁决的裁判：换会话只解决"照着抄"，要连带解决"还是他答"。
    bad_fam = GATE.model_family(exclude_auditor) if exclude_auditor else ""
    if bad_fam and bad_fam not in fams:
        fams = sorted([*fams, bad_fam])
        log(f"  · 终审换裁判：{exclude_auditor}（家族={bad_fam}）上一轮答的"
            f"不是裁决，本轮整个家族不再被选中")
    return fams


def _final_auditor(*, producer_model: str, producer_models: list[str] | None,
                   exclude_auditor: str, log,
                   escalation_model: str = "") -> tuple[str, list[str], dict | None, int]:
    """选 final 档终审裁判并排除生产者/坏裁判家族。

    返回 (代表生产者, 排除家族列表, 选中的 pick 或 None, rank 下限)。
    """
    from agent_stack.ops import checker as GATE
    rep, models = _producer_models(producer_model, producer_models)
    fams = _excluded_families(models, exclude_auditor, log)
    pick = GATE.choose_auditor(rep, gate=ReviewGate.FINAL.value,
                               exclude_family_extra=",".join(sorted(fams)),
                               require_independent=True)
    floor = GATE.GATE_POLICY[ReviewGate.FINAL.value]["min"]
    if escalation_model and pick["model"]:
        e_fam = GATE.model_family(escalation_model)
        e_score = GATE.model_score(escalation_model)
        if (pick["model"] != escalation_model and e_fam
                and e_fam not in fams and e_score >= floor):
            pick = {**pick, "model": escalation_model,
                    "provider": GATE.model_provider(escalation_model),
                    "family": e_fam, "score": e_score}
            log(f"  · 阶段提权裁判={escalation_model}（提权槽生效）")
    if not rep or not pick["model"] or pick["family"] in fams \
            or pick["score"] < floor:
        log("  终审拒绝：生产者未知或没有独立高 rank 候选")
        return rep, fams, None, floor
    if pick["degraded"]:
        log(f"  ! 终审裁判降级：{pick['why']}")
    log(f"  · 终审裁判={pick['model'] or '（无候选）'}"
        f"（家族={pick['family'] or '?'} rank={pick['score']:.0f}，"
        f"生产者={rep or '未知'}）")
    return rep, fams, pick, floor


def _inspect_final(checker, task, *, store, log, model: str,
                   producer_model: str, fresh_reason: str):
    """调用终审会话；返回 (verdict, raw, exc)。异常不抛，交调用方判。"""
    try:
        v, raw = checker.inspect(task, store=store, log=log,
                                 model=model, producer_model=producer_model,
                                 fresh_reason=fresh_reason)
        return v, raw, None
    except Exception as exc:  # noqa: BLE001
        return None, "", exc


def _first_verdict_gate(v, raw: str, fams: list[str], floor: int, log):
    """第一裁判结果的本地闸：停止/浅评审/跨家族身份/infra。

    全部通过返回 None；否则返回应直接交给 runner 的 FinalResult。
    """
    from agent_stack.ops import checker as GATE
    # **先分清是不是我们自己要收工**。被停止打断的终审在 `verdict` 里长得和
    # "网关没答话"一模一样（error + infra），照 infra 记就会留下一次不存在的
    # 上游故障，严重时把一次正常重启说成"终审连续不可用"。
    if SHUTDOWN.requested():
        log(f"  ⇢ 停止中：终审不作结论（{SHUTDOWN.reason()}）")
        return FinalResult(passed=False, verdict=v, raw=raw, stopped=True,
                           note="停止中：终审未作结论（不计失败）")
    if getattr(v, "shallow", False):
        log("  ⊘ 终审浅评审：重派已在 inspect 内做过一次，本轮不烧轮次")
        return FinalResult(passed=False, verdict=v, raw=raw, shallow=True,
                           note="终审评审不达深度下限（shallow_review）")
    # 跨家族核对不过去，就不是"另一个检查者"。仍然让它判（判了才有材料看），
    # 但把这句话钉在 note 上——否则一次同家族通过和一次真盲审通过
    # 在账本里长得一模一样。
    actual_family = GATE.model_family(v.auditor_model)
    if not v.infra and (not actual_family or actual_family in fams
                        or GATE.model_score(v.auditor_model) < floor):
        log("  终审拒绝：实际模型未跨家族或未达 rank 下限")
        return FinalResult(verdict=Verdict(verdict="error", infra=True,
                           reasons=["实际终审模型不满足家族独立性或 rank 下限"]),
                           raw=raw, note="终审身份校验失败，不接受模型自述通过")
    if v.infra:
        log(f"  ! 终审未跑成：{str((v.reasons or ['?'])[0])[:160]}")
        # infra 一律记 unparseable。空输出比"答了不可解析"更没有"续"的价值：它连可继续的评审记忆都没留下。统一交
        # FinalRetry（换裁判+新会话）；真上游抖动也只是多花一次重读材料的功夫，不烧 final_rounds。
        return FinalResult(passed=False, verdict=v, raw=raw,
                           unparseable=True,
                           note="终审未跑成（上游不可用，不计失败）")
    return None


def _task_with_lens(task, suffix: str):
    """返回 material 追加镜头段的任务副本（dataclass 走 replace，其余浅拷贝）。"""
    material = str(getattr(task, "material", "") or "") + str(suffix or "")
    if is_dataclass(task) and not isinstance(task, type):
        return _replace(task, material=material)
    import copy
    cloned = copy.copy(task)
    try:
        cloned.material = material
    except Exception:  # noqa: BLE001 # noqa: swallow（不可写副本时退回原任务，不阻断）
        return task
    return cloned


def _intent_lens_suffix() -> str:
    """第二裁判的独立镜头（与第一位裁判的代码/证据视角去相关）。

    Cursor 多 agent 的 review lenses 经验：没有任何单一镜头能覆盖全部问题，
    但去相关的镜头可以叠加。第一位裁判看完整材料（diff/验收/卫生），
    第二位刻意只从「意图对齐与用户价值」发问，降低两位同质化的误判/漏判。
    """
    return (
        "\n\n## 第二裁判独立镜头（意图与用户价值 · 与第一位裁判去相关）\n"
        "第一位裁判已按完整材料（diff、验收证据、卫生扫描）审过一轮。"
        "你作为第二位**独立**裁判，把判断集中在这三个问题（不必重复第一位裁判"
        "可能已报的代码细节）：\n"
        "1. 是否真正达成用户目标与任务书交付物：有没有偏题、主次颠倒、"
        "把内部机制/免责说明当成主体，漏掉用户显式要求；\n"
        "2. 质量/受众/体验类要求（若有 rubric）是否有**可复核的证据**"
        "（不能只有格式/存在性）；\n"
        "3. 声称「已验证/已完成」的地方是否有证据；未验证项与已知限制是否诚实披露。\n"
        "只按你从该镜头看到的问题下判；没有发现问题就 pass，"
        "不要把第一位裁判的结论当依据。\n"
    )


def _second_judge(checker, task, *, store, log, v, rep: str,
                  fams: list[str], floor: int):
    """开放性大型任务的第二独立裁判：返回 (v, early)；early 非 None 直接返回。"""
    from agent_stack.ops import checker as GATE
    first_fam = GATE.model_family(v.auditor_model)
    excl = sorted(set(fams) | ({first_fam} if first_fam else set()))
    pick2 = GATE.choose_auditor(rep, gate=ReviewGate.FINAL.value,
                                exclude_family_extra=",".join(excl),
                                require_independent=True)
    if (not pick2["model"] or pick2["family"] in excl
            or pick2["score"] < floor):
        # 开放性大型任务必须两个独立家族都通过。缺第二裁判时**不降级
        # 放行**：单裁判通过等于把"双盲"悄悄改回"单盲"，而这条 topic
        # 恰恰是最需要第二双眼的那一类。按 infra 处理：不烧轮次，
        # 等候选恢复；连续不可用由 runner 的 infra 闸转人工。
        log("  ! 终审面板：没有第二个独立高 rank 家族，拒绝放行（不降级）")
        return v, FinalResult(
            passed=False,
            verdict=Verdict(verdict="error", infra=True,
                            reasons=["终审面板缺第二独立家族裁判"]),
            note="终审面板候选不足，未放行", unparseable=True)
    log(f"  · 终审第二裁判={pick2['model']}"
        f"（家族={pick2['family']} rank={pick2['score']:.0f}）")
    lens_task = _task_with_lens(task, _intent_lens_suffix())
    v2, raw2, exc = _inspect_final(
        checker, lens_task, store=store, log=log, model=pick2["model"],
        producer_model=rep, fresh_reason="终审第二独立裁判（开放性任务面板）")
    if exc is not None:
        log(f"  ! 终审第二裁判调用失败：{type(exc).__name__}: {exc}")
        return v, FinalResult(
            passed=False, raw="",
            verdict=Verdict(verdict=VerdictKind.ERROR.value, infra=True,
                            reasons=[f"第二裁判 {type(exc).__name__}: {exc}"]),
            note="终审第二裁判未跑成（上游不可用）", unparseable=True)
    if SHUTDOWN.requested():
        return v, FinalResult(passed=False, verdict=v2, raw=raw2,
                              stopped=True, note="停止中：第二裁判未作结论")
    if getattr(v2, "shallow", False):
        return v, FinalResult(passed=False, verdict=v2, raw=raw2,
                              shallow=True, note="终审第二裁判不达深度下限")
    if v2.infra:
        return v, FinalResult(passed=False, verdict=v2, raw=raw2,
                              unparseable=True, note="终审第二裁判未跑成（上游不可用）")
    fam2 = GATE.model_family(v2.auditor_model)
    if not fam2 or fam2 in fams or fam2 == first_fam \
            or GATE.model_score(v2.auditor_model) < floor:
        log("  ! 终审面板第二裁判身份不合格，拒绝放行（不降级）")
        return v, FinalResult(
            passed=False,
            verdict=Verdict(verdict="error", infra=True,
                            reasons=["终审面板第二裁判身份不合格"]),
            raw=raw2, note="终审面板第二裁判身份校验失败，未放行")
    if not v2.passed:
        log(f"  ⊘ 终审第二裁判未通过：{v2.verdict}")
        return v, FinalResult(passed=False, verdict=v2, raw=raw2,
                              note="终审第二裁判未通过（面板）")
    v = _replace(v, effort={
        **v.effort,
        "panel": {"second": v2.auditor_model,
                  "second_family": fam2,
                  "cross_family": bool(v2.cross_family),
                  "degraded": False}})
    log("  ✓ 终审面板：两位独立家族裁判均通过")
    return v, None


def run(*, topic: str, goal: str, workspace: Path, report: str = "",
        results: list | None = None, merged: list[str] | None = None,
        store: TopicStore | None = None, checker=None,
        producer_model: str = "", producer_models: list[str] | None = None,
        fresh_reason: str = "", exclude_auditor: str = "",
        human_note: str = "", delivery: dict | None = None,
        panel: bool = False, features: str = "", log=None,
        escalation_model: str = "") -> FinalResult:
    """跑终审。`checker` 需要支持 `inspect()`（带只读工具）。

    `fresh_reason` 非空 = 这一轮**不续**上一条终审会话（见 `Checker.inspect`）。
    由 runner 决定：上一轮的裁决没解析出来时，那条会话的历史里已经躺着一段
    答不上的回答，续它等于让下一位裁判照着抄。

    `exclude_auditor` 非空 = 上一位**答得出声、答的不是裁决**的裁判模型名，
    这一轮它不再被选中。为什么换会话不够：换会话换的是记忆，不换的是**答题
    那个人**——他把同一份提示词回成 `<audio …>` 一次，就会在新会话里回第二次
    （实测 2026-11-04 12:31 / 15:05 / 15:55 三轮同一个模型同一段标签）。
    按家族排、不按名字排：同家族的端点共用一套服务栈，换名不换病，
    粒度也与下面的生产者家族排除一致。

    `producer_model` / `producer_models`：这一批产物的生产者（模型名）。
    终审的设计是"**另一个**高 rank 检查者"，而另一个必须由名字算出来：
    把所有生产者的家族一起排进 `exclude_family_extra`，只排一个代表等于
    其余家族仍可能给自己写的东西打分。留空 = 生产者未知 = 这一道挑不出
    跨家族裁判，`pick["degraded"]` 会记下这件事（见下面的 log 行）。
    """
    from agent_stack.agents.base import AgentTask
    from agent_stack.agents.checker import Checker

    log = log or (lambda m: None)
    if SHUTDOWN.requested():
        return FinalResult(stopped=True, note="停止中：终审未选人、未起会话")
    store = store or TopicStore()
    checker = checker or Checker(gate=ReviewGate.FINAL.value, log=log)

    material = build_material(topic=topic, goal=goal, workspace=workspace,
                              report=report, results=results, merged=merged,
                              human_note=human_note, delivery=delivery,
                              features=features)

    # 选裁判：`gate=final` 档（44+），排掉这一批**所有**生产者的家族。
    # 为什么要自己选而不交给会话的默认链：默认链按角色与难度挑人，
    # 它不知道生产者是谁，于是"高 rank 的检查者"这句话里只有前半句成立。
    _rep, _fams, pick, floor = _final_auditor(
        producer_model=producer_model, producer_models=producer_models,
        exclude_auditor=exclude_auditor, log=log,
        escalation_model=escalation_model)
    if pick is None:
        # unparseable=True：infra 一律走 FinalRetry——"候选不足未起会话"与"跑了但没跑成"是同一种"没有可续的评审记忆"，
        # 漏标会让 resume 周期空转（沙箱下供给表读不到时本分支必经，test-audit-recovery [A] 全量红）。
        return FinalResult(verdict=Verdict(verdict="error", infra=True,
                           reasons=["没有满足高 rank 与跨家族约束的终审候选"]),
                           note="终审候选不足，未起会话", unparseable=True)

    from agent_stack.flow.budget_envelope import impl_budget
    budget = impl_budget()
    task = AgentTask(
        goal="对本次 topic 的全部改动做终审",
        timeout=budget, time_budget=budget,
        cwd=workspace,
        material=material,
        read_set=["（用 file 工具按需读）"],
        session=(topic, "checker:final"),
        task_id=f"{topic}-final", topic=topic, workstream="final",
    )

    v, raw, exc = _inspect_final(checker, task, store=store, log=log,
                                 model=pick["model"], producer_model=_rep,
                                 fresh_reason=fresh_reason)
    if exc is not None:
        log(f"  ! 终审调用失败：{type(exc).__name__}: {exc}")
        return FinalResult(passed=False, raw="",
                           verdict=Verdict(verdict=VerdictKind.ERROR.value,
                                           infra=True,
                                           reasons=[f"{type(exc).__name__}: {exc}"]),
                           note="终审未跑成（上游不可用）")

    early = _first_verdict_gate(v, raw, _fams, floor, log)
    if early is not None:
        return early

    # F1 面板（AGENT_STACK_F1_PANEL，默认关）：多位终审员 mixture/
    # majority 聚合缺陷与分歧留痕。debate 在 inspect 路径降为
    # mixture（每位终审员是带工具的长会话，复判轮成本翻倍且
    # 材料相同，收益不抵）；面板结论不替代确定性交付闸，
    # 任一成员 infra/身份不合格按既有面板口径 fail-closed 不放行。
    from agent_stack.flow.checker_panel_wiring import f1_panel_mode
    _f1_mode = f1_panel_mode(log=log)
    if _f1_mode != "off" and not panel:
        return _f1_panel(
            checker=checker, task=task, store=store, log=log, first=v,
            raw=raw, mode=_f1_mode, rep=_rep, fams=_fams, floor=floor)
    # 开放性大型任务的**第二独立裁判**。一个模型说 pass 不够：它可能只看了
    # 报告写得顺，没有判断"现实结果是否真的达成"。第二个裁判必须来自
    # 生产者之外、且与第一裁判不同的家族；两边都 pass 才放行。
    if panel and v.passed:
        v, early = _second_judge(checker, task, store=store, log=log, v=v,
                                 rep=_rep, fams=_fams, floor=floor)
        if early is not None:
            return early

    if v.passed:
        log("  ✓ 终审通过")
        # note 里带上"谁判的 / 是不是跨家族"：这是这条 topic 进主线的最后一道
        # 签字，只写"终审通过"的话，事后无从区分一次真盲审和一次同家族盖章。
        _tail = (f"｜裁判={v.auditor_model or '?'}"
                 f"{'（跨家族）' if v.cross_family else '（未跨家族）'}")
        return FinalResult(passed=True, verdict=v, raw=raw,
                           note="终审通过" + _tail)

    log(f"  ⊘ 终审未通过：{v.verdict}｜{len(v.actionable)} 条可执行缺陷")
    for d in v.actionable[:4]:
        log(f"    - {d.where}: {d.what[:80]} → {d.fix[:80]}")
    return FinalResult(passed=False, verdict=v, raw=raw,
                       note=f"终审未通过（{v.verdict}）")

def _f1_panel_n() -> int:
    """面板成员数：环境变量坏值回 3，钳制在 1..7。"""
    import os
    try:
        n = int(os.environ.get("AGENT_STACK_CHECKER_PANEL_N", "") or 3)
    except ValueError:  # noqa: swallow（坏值回默认 3，开关面不崩终审）
        n = 3
    return max(1, min(7, n))


def _f1_panel_member(*, i: int, checker, task, store, log, rep: str,
                     fams: list[str], used: set, floor: int, raw: str):
    """跑 F1 面板的第 i 位（i 从 1 起）成员。

    返回 ``(early, vote, calls_added)``：
    - 候选不足/执行异常/停止/浅评审/身份不合格时 ``early`` 是直接收口的
      FinalResult，``vote=None``；
    - 成功时 ``early=None``、``vote`` 是可入面板的 PanelVote，并把该家族
      加入 ``used``；inspect 成功（含随后提前返回）时 calls_added=1。
    """
    from agent_stack.flow import checker_panel as PANEL
    from agent_stack.ops import checker as GATE
    excl = sorted(set(fams) | used)
    pick = GATE.choose_auditor(
        rep, gate=ReviewGate.FINAL.value,
        exclude_family_extra=",".join(excl), require_independent=True)
    if not pick["model"] or pick["family"] in excl \
            or pick["score"] < floor:
        log("  ! F1 面板：独立高 rank 家族不足，拒绝放行（不降级）")
        return FinalResult(
            passed=False,
            verdict=Verdict(verdict="error", infra=True,
                            reasons=["F1 面板缺独立家族终审员"]),
            raw=raw, note="F1 面板候选不足，未放行",
            unparseable=True), None, 0
    try:
        lens_task = _task_with_lens(task, _intent_lens_suffix())
        vi, raw_i = checker.inspect(
            lens_task, store=store, log=log, model=pick["model"],
            producer_model=rep,
            fresh_reason=f"F1 面板第 {i + 1} 位终审员")
    except Exception as exc:  # noqa: BLE001
        return FinalResult(
            passed=False, raw="",
            verdict=Verdict(verdict=VerdictKind.ERROR.value,
                            infra=True,
                            reasons=[f"F1 面板成员 {type(exc).__name__}: {exc}"]),
            note="F1 面板成员未跑成（上游不可用）", unparseable=True), None, 0
    if SHUTDOWN.requested():
        return FinalResult(passed=False, verdict=vi, raw=raw_i,
                           stopped=True, note="停止中：F1 面板未作结论"), None, 1
    if getattr(vi, "shallow", False):
        return FinalResult(passed=False, verdict=vi, raw=raw_i,
                           shallow=True, note="F1 面板成员不达深度下限"), None, 1
    fam = GATE.model_family(vi.auditor_model)
    if vi.infra or not fam or fam in fams or fam in used \
            or GATE.model_score(vi.auditor_model) < floor:
        return FinalResult(
            passed=False,
            verdict=Verdict(verdict="error", infra=True,
                            reasons=["F1 面板成员身份不合格或未跑成"]),
            raw=raw_i, note="F1 面板成员校验失败，未放行",
            unparseable=True), None, 1
    used.add(fam)
    vote = PANEL.PanelVote(
        checker_id=vi.auditor_model or f"panel-{i}", verdict=vi)
    return None, vote, 1


def _f1_panel(*, checker, task, store, log, first, raw, mode, rep,
              fams, floor) -> FinalResult:
    """F1 面板聚合：第一位已判，再派 N-1 位不同家族终审员。

    预算口径：本路径无 topic 预算信封句柄，调用数记进
    verdict.effort.panel_calls 供上层记账；Quad F1 路径的
    信封记账在 quad_runner._dispatch_checker。成员候选不足/
    infra/身份不合格一律 fail-closed（不降级单裁判放行）。
    """
    from agent_stack.flow import checker_panel as PANEL
    from agent_stack.ops import checker as GATE

    n = _f1_panel_n()
    votes = [PANEL.PanelVote(
        checker_id=first.auditor_model or "panel-0", verdict=first)]
    used = {GATE.model_family(first.auditor_model)} - {""}
    calls = 1
    for i in range(1, n):
        early, vote, added = _f1_panel_member(
            i=i, checker=checker, task=task, store=store, log=log,
            rep=rep, fams=fams, used=used, floor=floor, raw=raw)
        calls += added
        if early is not None:
            return early
        votes.append(vote)
    panel = (PANEL.majority_vote(votes) if mode == "majority"
             else PANEL.mixture_aggregate(votes))
    panel.meta.update({"mode": mode, "requested_n": n, "calls": calls,
                       "gate": "F1"})
    issues = [d.defect for d in panel.defects]
    kind = {"pass": VerdictKind.PASS.value,
            "reject": VerdictKind.REJECT.value,
            "manual": VerdictKind.MANUAL.value}.get(
                panel.conclusion, VerdictKind.INFRA.value)
    verdict = Verdict(
        verdict=kind, issues=issues,
        defects=[f"{d.where}: {d.what}" for d in issues],
        reasons=(["F1 面板平票，交人工/控制面裁决"]
                 if panel.meta.get("tie") else []),
        confidence=panel.confidence,
        auditor_model="panel[f1-" + mode + "]:"
        + ",".join(sorted(v.checker_id for v in votes)),
        infra=panel.conclusion == "infra", gate=ReviewGate.FINAL.value,
        cross_family=all(v.verdict.cross_family for v in votes),
        producer_model=rep,
        effort={"panel": panel.to_dict(), "panel_calls": calls})
    passed = panel.conclusion == "pass"
    log(f"  ⇢ F1 面板 {mode}：{panel.conclusion}"
        f"（分歧率 {panel.disagreement_rate}，调用 {calls}）")
    return FinalResult(
        passed=passed, verdict=verdict, raw=raw,
        note=("F1 面板通过" if passed
              else f"F1 面板未通过（{panel.conclusion}）"))


def merged_files(topic: str, workspace: Path, *, limit: int = 40) -> list[str]:
    """本次 topic 合并进主线的文件清单。

    从 git 历史取"最近一个 merge commit 带来的文件"。取不到就返回空——
    **不猜**。空清单会让终审看到"未记录"，那比一份错的清单好。
    """
    from agent_stack.ports import gitcmd as GITCMD
    r = GITCMD.run(["log", "--name-only", "--pretty=format:", "-1",
                    "--merges"], cwd=str(workspace),
                  capture_output=True, text=True)
    if r.returncode != 0:
        return []
    files = [x.strip() for x in (r.stdout or "").splitlines() if x.strip()]
    seen, out = set(), []
    for f in files:
        if f in seen:
            continue
        seen.add(f)
        out.append(f)
    return out[:limit]


__all__ = ["FinalResult", "run", "build_material", "merged_files"]
