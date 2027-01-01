"""教训层 —— 把一次经历提炼成**可泛化**的原则，而不是又一条流水。

为什么独立于 knowledge 沉淀（`autonomy._distill`）
------------------------------------------------
landing 条目是**事实**：这个 topic 花了几轮、被挑过哪些缺陷。它是记忆，
不是学习——下次遇到"类似但不相同"的目标，照抄事实就是过拟合：文件名不同、
接口不同，逐字复用直接失效。

教训层回答的是另一件事：**这一类问题**的坑是什么、判断依据是什么、
什么时候不适用。它必须抽象到"换一个文件名仍然成立"的层面才允许落盘。

三道防过拟合闸（提示词 + 代码，缺一不可）：
  1. `principle` 里不许出现具体路径/文件名（代码校验：含 "/" 或以
     .py/.md/.json 结尾的词 → 打回重写一次，仍不过就丢弃——宁可少一条
     教训，不要一条只会背题的教训）；
  2. 必须写 `applies`（什么情况适用）与 `avoid`（什么情况不适用/反例）——
     没有适用边界的"原则"是口号，`_validate` 直接判 degenerate；
  3. **去重靠覆盖不靠堆叠**：文件名 = `lesson-<category>.md`，同一类目的
     新教训由模型对照旧版做合并改写（不是追加第 N 条相似的）——教训库
     膨胀到几十条相似的，检索命中后反而稀释真正有用的那条。

三种来源（用户设计里"理解"的三种输入）：
  · landed      交付了——这次为什么顺/哪里磨人；
  · failed      判死了——根因是模型能力、提示词、闸门还是环境（自动重试
                用尽后的"吃透"，而不是把尸体再标一遍）；
  · human_fix   人介入了——**人为什么要说话**：人的原话就是"系统哪里
                不合期望"的最高质量信号，交付后必须回答"下次怎么不犯"。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from agent_stack.core import token_budget as _TB
from agent_stack.core.jsonx import extract_json
from agent_stack.flow.evolution import leakage_critic
from agent_stack.flow.gate_candidates import KINDS as _GATE_KINDS
from agent_stack.store.topic import now

CATEGORIES = ("planning", "execution", "verification", "model-selection",
              "process", "human-interface")
ACTIONS = ("check", "rule", "drop")
LESSON_SCHEMA = """{"category": "planning|execution|verification|model-selection|process|human-interface",
 "action": "check|rule|drop",
 "principle": "一条可泛化的原则（≤120字，不含具体文件名/路径/主题名）",
 "why": "为什么这条修正有效（根因/机制，不是复述现象）",
 "compare": "对比：旧做法 vs 新做法/备选，差在哪、代价是什么",
 "applies": ["什么情况适用（1~3条，同样不含具体路径）"],
 "avoid": ["什么情况不适用/反例（0~2条）"],
 "evidence": ["支撑这条原则的具体事实（来自材料，可含文件名）"],
 "same_as": "若与给定旧教训本质重复，填旧教训标题并只做措辞改进；否则空串",
 "check": {"kind": "test|lint|arch|doc|verify", "target": "可执行检查落点（命令/文件/规则名）", "description": "这条检查要断言什么；仅 action=check 时填写，其余给 {}"}}"""

_SYS = (
    "你把一次多智能体交付/失败的经历提炼成一条**可泛化的工程教训**。\n"
    "硬性要求：\n"
    "1. principle 必须抽象到「换一个文件名/项目名仍然成立」的层面；\n"
    "   出现具体路径、文件名、主题名就是失败。\n"
    "2. 必须给出适用边界（applies）与不适用情形（avoid）——没有边界的\n"
    "   原则是口号。宁可具体而窄，不要宽而空。\n"
    "3. 只允许一个知识点。想写第二条，说明你在贪多——挑最疼的那条。\n"
    "4. evidence 里的事实必须逐字来自材料，不许添油加醋。\n"
    "5. **why** 写清根因/机制（为什么这条修正有效），**compare** 写清\n"
    "   旧做法与新做法/备选的差别与代价——没有对比的总结只是复述。\n"
    "6. 与旧教训本质重复时，填 same_as 并输出改进后的合并版（覆盖旧版）。\n"
    "7. action 三选一：能转成可执行/可检查门槛（测试、lint、架构断言、\n"
    "   文档校验、验证命令）的教训填 check，并填 check.kind（test|lint|arch|\n"
    "   doc|verify）/target/description；只适合留作原则文字的填 rule；\n"
    "   一次性、无行动价值的填 drop。非 check 时 check 给 {}。\n"
    "只输出 JSON，第一个字符必须是 `{`。"
)


def _facts_text(facts: dict) -> str:
    parts = [f"# 类型：{facts.get('kind', '')}",
             f"# 目标\n{str(facts.get('goal') or '（未记录）')[:600]}"]
    if facts.get("rounds"):
        parts.append("# 轮数账\n" + "、".join(
            f"{k} {v} 轮" for k, v in sorted(facts["rounds"].items()) if v))
    if facts.get("defects"):
        parts.append("# 一路上被检查者挑过的缺陷\n"
                     + "\n".join(f"- {d}" for d in facts["defects"][:8]))
    if facts.get("reason"):
        parts.append(f"# 结局/根因线索\n{str(facts['reason'])[:400]}")
    if facts.get("human_prompt"):
        parts.append(("# 人为什么介入（原话——这是\"系统哪里不合期望\"的最高"
                      "质量信号，principle 要回答\"下次怎么不犯\"）\n")
                     + str(facts["human_prompt"])[:800])
    if facts.get("old"):
        parts.append(("# 已有的同目录教训（若本质重复，填 same_as 并输出合并版）\n")
                     + str(facts["old"])[:1200])
    return "\n\n".join(parts)


def _has_artifact(principle: str) -> bool:
    """principle 里是否还带着具体产物痕迹（路径/文件名/主题名）。"""
    t = str(principle or "")
    if "/" in t or "\\" in t:
        return True
    return bool(re.search(r"\b\w+\.(?:py|md|json|sh|ya?ml|txt)\b", t))


def _as_obj(raw):
    """模型返回的三种形状都接：dict（complete_json 新版）/ str-JSON /
    带前后文的 str（extract_json 自己会解析成 dict）。"""
    if isinstance(raw, dict):
        return raw
    x = extract_json(raw)
    if isinstance(x, dict):
        return x
    if isinstance(x, str) and x:
        return json.loads(x)
    return {}


def _txt(obj: dict, key: str, limit: int) -> str:
    """取字符串字段：去空白并截断到 limit。"""
    return str(obj.get(key) or "").strip()[:limit]


def _txt_list(obj: dict, key: str, item_limit: int, count: int) -> list:
    """取字符串列表字段：逐项去空白截断，最多 count 项。"""
    return [str(x).strip()[:item_limit] for x in (obj.get(key) or [])[:count]]


def _lesson_applies(obj: dict) -> list:
    """解析 applies：去空白、丢弃空项。"""
    return [str(x).strip() for x in (obj.get("applies") or []) if str(x).strip()]


def _lesson_fields(obj: dict) -> tuple[str, str, list, str]:
    """归一化四个字段：category/principle/applies/action（action 缺省 rule）。"""
    cat = str(obj.get("category") or "").strip().lower()
    principle = str(obj.get("principle") or "").strip()
    applies = _lesson_applies(obj)
    action = str(obj.get("action") or "").strip().lower() or "rule"
    return cat, principle, applies, action


def _lesson_record(obj: dict, *, cat: str, principle: str, applies: list,
                   action: str, check: dict) -> dict:
    """组装落盘教训对象（截断与字段白名单集中在此）。"""
    return {
        "category": cat,
        "principle": principle[:240],
        "why": _txt(obj, "why", 600),
        "compare": _txt(obj, "compare", 600),
        "applies": applies[:3],
        "avoid": _txt_list(obj, "avoid", 160, 2),
        "evidence": _txt_list(obj, "evidence", 200, 4),
        "same_as": _txt(obj, "same_as", 200),
        "action": action,
        "check": check,
    }


def _lesson_gate(cat: str, principle: str, action: str, applies: list) -> str | None:
    """字段闸（action/category/principle 长度与过拟合/applies 边界）：返回拒因或 None。"""
    if action not in ACTIONS:
        return f"action 非法：{action!r}"
    if cat not in CATEGORIES:
        return f"category 非法：{cat!r}"
    if len(principle) < 12:
        return "principle 太短，不像一条原则"
    if _has_artifact(principle):
        return "principle 含具体路径/文件名（过拟合，拒绝落盘）"
    if not applies:
        return "没有适用边界（applies 为空的原则是口号）"
    return None


def _lesson_check_spec(obj: dict) -> tuple[dict, str | None]:
    """action=check 的 check 规格闸：返回 (check, 拒因)。"""
    raw = obj.get("check")
    if not isinstance(raw, dict):
        return {}, "action=check 但 check 不是对象"
    ckind = str(raw.get("kind") or "").strip().lower()
    ctarget = str(raw.get("target") or "").strip()
    cdesc = str(raw.get("description") or "").strip()
    if ckind not in _GATE_KINDS:
        return {}, f"check.kind 非法：{ckind!r}"
    if not ctarget or not cdesc:
        return {}, "check 缺少 target/description"
    check = {"kind": ckind, "target": ctarget, "description": cdesc}
    if isinstance(raw.get("rule_spec"), dict):
        check["rule_spec"] = raw["rule_spec"]
    for key in ("fault_samples", "positive_samples", "positive"):
        if raw.get(key):
            check[key] = raw[key]
    return check, None


def _lesson_text(obj: dict) -> str:
    """Concatenate every lesson field for the runtime leakage critic."""
    parts = [str(obj.get(k) or "") for k in
             ("category", "principle", "why", "compare", "same_as",
              "action", "check")]
    for key in ("applies", "avoid", "evidence"):
        val = obj.get(key) or []
        if isinstance(val, (list, tuple)):
            parts.extend(str(x) for x in val)
        else:
            parts.append(str(val))
    return "\n".join(parts)


def _validate(obj: dict) -> tuple[dict, str]:
    """三道闸的代码侧。返回 `(教训, 拒因)`；拒因非空 = 这条不许落盘。"""
    ok_leak, leak_why = leakage_critic(_lesson_text(obj),
                                       obj.get("touched_paths"))
    if not ok_leak:
        return {}, f"评测集泄漏（leakage_critic）：{leak_why}"
    cat, principle, applies, action = _lesson_fields(obj)
    why = _lesson_gate(cat, principle, action, applies)
    if why:
        return {}, why
    check: dict = {}
    if action == "check":
        check, why = _lesson_check_spec(obj)
        if why:
            return {}, why
    return _lesson_record(obj, cat=cat, principle=principle, applies=applies,
                          action=action, check=check), ""


def lesson_path(life_dir: Path, category: str) -> Path:
    return Path(life_dir) / "knowledge" / f"lesson-{category}.md"


def render(lesson: dict, *, source: str, at: str) -> str:
    lines = [f"# lesson[{lesson['category']}]: {lesson['principle']}",
             f"- 来源：{source}｜更新：{at}"]
    if lesson.get("why"):
        lines.append("- 为什么：" + lesson["why"])
    if lesson.get("compare"):
        lines.append("- 对比：" + lesson["compare"])
    if lesson.get("applies"):
        lines.append("- 适用：" + "；".join(lesson["applies"]))
    if lesson.get("avoid"):
        lines.append("- 不适用：" + "；".join(lesson["avoid"]))
    if lesson.get("evidence"):
        lines.append("- 证据：")
        lines += [f"  - {e}" for e in lesson["evidence"]]
    return "\n".join(lines) + "\n"


def lessons_enabled() -> bool:
    """教训提炼的总开关：AGENT_STACK_LESSONS=0 一票否决（测试离线闸——
    run-local 与直跑的测试都设它，否则每一次 note_integrated/settle 都会
    发真模型调用，把测试套件变成烧额度加悬挂的怪物）；否则读面板
    autonomy.lessons。读不到按开。"""
    if os.environ.get("AGENT_STACK_LESSONS", "") == "0":
        return False
    try:
        from agent_stack import limits as L
        return bool(L.get("autonomy.lessons", True))
    except Exception:  # noqa: BLE001  # noqa: swallow（面板坏了按开：学习回路不该因面板故障静默死掉）
        return True


def distill(store, name: str, *, kind: str, life_dir: Path,
            human_prompt: str = "", reason: str = "",
            llm=None, log=None, attempts: int = 2) -> dict:
    """从一条 topic 的旅程提炼教训。**失败不抛**：教训是锦上添花，
    交付/重试/介入的主流程一格都不该被它拖住。"""
    log = log or (lambda m: None)
    out: dict = {"kind": kind, "topic": name, "ok": False}
    try:
        t = store.load(name)
        facts = {
            "kind": kind, "goal": t.goal,
            "rounds": {k: v for k, v in (t.rounds or {}).items()
                       if k not in ("infra_streak", "legacy")},
            "defects": _defects_of(store, name),
            "reason": reason or t.closed_reason or "",
            "human_prompt": human_prompt,
        }
        # 旧版同目录教训：给模型对照去重/合并
        old = ""
        # 先按当前材料猜类目不可靠，所以把全部现有 lesson 的首行给模型看
        kdir = Path(life_dir) / "knowledge"
        try:
            heads = []
            for f in sorted(kdir.glob("lesson-*.md"))[:8]:
                heads.append(f"- [{f.stem.replace('lesson-', '')}] "
                             + f.read_text(encoding="utf-8").splitlines()[0][:120])
            old = "\n".join(heads)
        except OSError:  # noqa: swallow（知识库读不到：当没有旧教训）
            old = ""
        facts["old"] = old
        if llm is None:
            from agent_stack.gateways.model import complete_json as _cj
            llm = _cj
        ask = "\n\n只输出 JSON：\n" + LESSON_SCHEMA
        raw = llm(_facts_text(facts) + ask,
                  kind="review", agent="lessons",
                  system=_SYS, max_tokens=_TB.LESSON_TOKENS, timeout=180)
        # complete_json 的返回形状有过漂移（str / dict 都出现过）：两种都接，
        # 判定统一走 _validate——不在这里挑食。
        obj = _as_obj(raw)
        lesson, why = _validate(obj)
        if not lesson and attempts > 1:
            # 打回一次：把拒因告诉它，仍不过就放弃（宁可少一条）
            raw = llm(_facts_text(facts)
                      + f"\n\n上一次输出被拒：{why}。修正后只输出 JSON：\n"
                      + LESSON_SCHEMA,
                      kind="review", agent="lessons",
                      system=_SYS, max_tokens=_TB.LESSON_TOKENS, timeout=180)
            lesson, why = _validate(_as_obj(raw))
        if not lesson:
            out["why"] = why
            log(f"  ⊘ 教训被拒（{why}），不落盘")
            return out
        if lesson["action"] == "drop":
            out["why"] = "action=drop"
            log(f"  ⊘ 教训判为 drop（{kind}:{name}），不落盘")
            return out
        if lesson["action"] == "check":
            import agent_stack.flow.gate_candidates as GC
            ck = lesson["check"]
            embedded_spec = ck.get("rule_spec")
            spec, spec_err = GC.synthesize_rule_spec(
                rule_spec=embedded_spec
                if isinstance(embedded_spec, dict) else None,
                check=ck, target=ck["target"],
                description=ck["description"],
                principle=lesson["principle"])
            if isinstance(embedded_spec, dict) and spec is None:
                out.update(ok=False, why=spec_err)
                log(f"  ⊘ rule_spec 非法，拒绝入队：{spec_err}")
                return out
            faults = ck.get("fault_samples") or ck.get("positive_samples") \
                or ck.get("positive")
            cand = GC.make_candidate(
                kind=ck["kind"], target=ck["target"],
                description=ck["description"], principle=lesson["principle"],
                category=lesson["category"], topic=name,
                source=f"lesson:{kind}:{name}", evidence=lesson.get("evidence"),
                rule_spec=spec, fault_samples=faults)
            live_items = None
            if ck["kind"] == "lint":
                live_items = GC.collect_source_samples()
            if ck["kind"] == "lint" and spec is None:
                probe = {k: v for k, v in cand.items() if k != "id"}
                verified = GC.verify_candidate(
                    probe, live_samples=live_items, life_dir=life_dir)
                out["verified"] = verified
                if verified.get("false_positives"):
                    out.update(ok=False,
                               why="lint 候选误报存量源码，已拒止",
                               verified=verified)
                    log("  ⊘ lint 候选误报存量源码，已拒止")
                    return out
                cand = {**cand, "verified": verified}
            rec, _new = GC.record_candidate(
                cand, life_dir=life_dir, fault_samples=faults,
                live_samples=live_items)
            if isinstance(rec, dict) and rec.get("rejected"):
                out.update(ok=False,
                           why=rec.get("reason")
                           or "双盲验真未通过，拒绝入队",
                           verified=rec.get("verified"))
                log(f"  ⊘ 候选双盲验真未通过：{rec.get('reason')}")
                return out
            if isinstance(rec, dict) and rec.get("verified"):
                out["verified"] = rec["verified"]
            out.update(ok=True, action="check", candidate_id=rec["id"], path="")
            log(f"  ✓ 闸门候选 {rec['id']}")
            return out
        if lesson.get("same_as") and not _changed(lesson, old):
            out["why"] = "same_as 且无实质更新"
            return out
        path = lesson_path(life_dir, lesson["category"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render(lesson, source=f"{kind}:{name}", at=now()),
                        encoding="utf-8")
        out.update(ok=True, path=str(path.name), category=lesson["category"])
        log(f"  ✓ 教训落盘：{path.name}")
        return out
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（教训提炼失败不拖主流程：上游429/解析失败都只是少一条教训）
        out["why"] = f"{type(exc).__name__}: {exc}"[:160]
        log(f"  ! 教训提炼失败：{out['why']}")
        return out


def _changed(lesson: dict, old: str) -> bool:
    """same_as 时也要有实质更新才覆盖：principle 与旧版逐字相同 = 没变。"""
    return lesson["principle"] not in (old or "")


def _defects_of(store, name: str) -> list[str]:
    from agent_stack.flow.review_facts import _review_defects
    return _review_defects(store, name)


__all__ = ["distill", "lesson_path", "CATEGORIES", "ACTIONS",
           "LESSON_SCHEMA", "leakage_critic"]
