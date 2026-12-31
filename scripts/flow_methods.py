#!/usr/bin/env python3
"""flow 维护面子命令：gates / decisions / verify-skill（从 flow.py 拆出，防上帝文件）。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))


def cmd_gates(args) -> int:
    """闸门候选队列：同错成闸（lessons/correct）的人工审批面。"""
    from agent_stack.flow import gate_candidates as GC
    act = getattr(args, "action", "list") or "list"
    if act == "list":
        rows = GC.load_candidates()
        status = str(getattr(args, "status", "pending") or "pending")
        if status != "all":
            rows = [r for r in rows if str(r.get("status") or "") == status]
        if getattr(args, "json", False):
            print(json.dumps(rows, ensure_ascii=False, indent=1))
            return 0
        print(GC.format_table(rows))
        return 0
    if act == "scan":
        out = GC.scan_repeated_defects(min_count=int(args.min_count or 2))
        if getattr(args, "json", False):
            print(json.dumps(out, ensure_ascii=False, indent=1))
            return 0
        if not out:
            print("没有达到阈值的跨 Topic 重复缺陷")
            return 0
        for row in out:
            mark = "新增" if row.get("created") else "已存在"
            print(f"  {mark} {row.get('candidate_id')}  "
                  f"{row.get('topic_count')} 个 Topic  {row.get('fingerprint')}")
        return 0
    if act in ("approve", "reject"):
        cid = str(getattr(args, "id", "") or "").strip()
        if not cid:
            print(f"需要候选 id：flow.py gates {act} <id>")
            return 2
        decision = "approved" if act == "approve" else "rejected"
        rec = GC.decide(cid, decision,
                        by=str(getattr(args, "by", "") or
                               os.environ.get("USER", "cli")),
                        note=str(getattr(args, "note", "") or ""))
        if rec is None:
            print(f"未找到可裁决的 pending 候选：{cid}")
            return 1
        if getattr(args, "json", False):
            print(json.dumps(rec, ensure_ascii=False, indent=1))
        else:
            print(f"{cid} → {rec.get('status')}")
        return 0
    print(f"未知动作：{act}")
    return 2


def cmd_decisions(args, *, store_fn, topic_not_found) -> int:
    """从 Topic 账本派生 DECISIONS.md / decisions.tsv（只读派生，不编造）。"""
    from agent_stack.flow import decision_journal as DJ
    store = store_fn()
    name = args.topic
    if not store.exists(name):
        return topic_not_found(name, args)
    tdir = store.dir(name)
    if getattr(args, "write", False):
        res = DJ.write_journal(tdir, topic=name)
        if getattr(args, "json", False):
            print(json.dumps(res, ensure_ascii=False, indent=1))
        else:
            print(f"DECISIONS 已写入：{res['md']}、{res['tsv']}（{res['rows']} 行）")
        return 0
    rows = DJ.collect_rows(tdir)
    if getattr(args, "json", False):
        print(json.dumps({"schema": DJ.SCHEMA, "topic": name, "rows": rows},
                         ensure_ascii=False, indent=1))
        return 0
    print(DJ.render_markdown(rows, topic=name), end="")
    return 0


def _verify_skill_init(args, ws, VS) -> int:
    """verify-skill init：落盘验证技能骨架。"""
    name = str(getattr(args, "name", "") or "").strip()
    if not name:
        print("用法：flow.py verify-skill init <name> [--workspace DIR]")
        return 2
    try:
        out = VS.scaffold(ws, name,
                          title=str(getattr(args, "title", "") or ""),
                          surface=str(getattr(args, "surface", "cli") or "cli"))
    except (ValueError, FileExistsError) as exc:
        print(f"× {exc}")
        return 1
    if getattr(args, "json", False):
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        print(f"已创建验证技能草稿：{out['dir']}（占位未填；后续用 check 校验）")
    return 0


def _verify_skill_resolve_dir(args, ws, VS):
    """prove 的目标技能目录：显式 name 或工作区唯一子目录；失败返回 (None, rc)。"""
    root = ws / VS.ROOT_DIR
    name = str(getattr(args, "name", "") or "").strip()
    if name:
        try:
            return VS.skill_dir(ws, name), None
        except ValueError as exc:
            print(f"× {exc}")
            return None, 2
    subs = sorted(d for d in root.iterdir() if d.is_dir()) if root.is_dir() else []
    if len(subs) != 1:
        print("用法：flow.py verify-skill prove <name> [--workspace DIR] [--strict]")
        return None, 2
    return subs[0], None


def _print_prove_result(res, sdir) -> int:
    """prove 文本报告（结论行、步骤与问题列表）；返回退出码。"""
    ev = res.get("evidence") or {}
    print(f"{'✓' if res.get('ok') else '✗'} prove {sdir.name} "
          f"feature={res.get('feature')} mutation={res.get('mutation')} "
          f"evidence={ev.get('before')}→{ev.get('after')}")
    for st in res.get("steps") or []:
        print(f"    - {st.get('name')}: rc={st.get('rc')}"
              + (f"  {st.get('detail')}" if st.get("detail") else ""))
    for issue in res.get("issues") or []:
        print(f"    ✗ {issue}")
    return 0 if res.get("ok") else 1


def _verify_skill_prove(args, ws, VS) -> int:
    """verify-skill prove：真跑自证并落回执（doctor→drive→证据→cleanup→mutation）。"""
    sdir, rc = _verify_skill_resolve_dir(args, ws, VS)
    if sdir is None:
        return rc or 2
    res = VS.prove_skill(sdir,
                         feature=str(getattr(args, "feature", "") or ""),
                         strict=bool(getattr(args, "strict", False)))
    try:
        VS.write_proof_receipt(sdir, res)
    except OSError:  # noqa: swallow（回执写失败不改变证伪结果，下次重跑可补）
        pass
    if getattr(args, "json", False):
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0 if res.get("ok") else 1
    return _print_prove_result(res, sdir)


def _print_verify_skill_rows(skills) -> None:
    """逐技能打印校验结果（✓/✗ 与问题列表）。"""
    for skill in skills:
        mark = "✓" if skill.get("ok") else "✗"
        print(f"{mark} {skill.get('name')}")
        for issue in skill.get("issues") or []:
            print(f"    - {issue}")


def _verify_skill_list(args, ws, VS) -> int:
    """verify-skill check（默认动作）：校验工作区全部验证技能。"""
    res = VS.validate_workspace(ws)
    if getattr(args, "json", False):
        print(json.dumps(res, ensure_ascii=False, indent=1))
        return 0 if res.get("ok") else 1
    if not res.get("skills"):
        print(f"未发现验证技能（可在项目工作区创建 {VS.ROOT_DIR}/<name>）")
        return 0 if res.get("ok") else 1
    _print_verify_skill_rows(res.get("skills") or [])
    return 0 if res.get("ok") else 1


def cmd_verify_skill(args) -> int:
    """项目级验证技能（.agent-stack/verify）的脚手架、自证与结构校验。"""
    from agent_stack.flow import verify_skill as VS
    ws = Path(args.workspace).expanduser().resolve()
    if args.action == "init":
        return _verify_skill_init(args, ws, VS)
    if args.action == "prove":
        return _verify_skill_prove(args, ws, VS)
    return _verify_skill_list(args, ws, VS)


def cmd_cost(args, *, store_fn, topic_not_found) -> int:
    """阶段成本分账：生成/验证/返工/其他（只读 attempts.jsonl）。"""
    from agent_stack.flow import phase_cost as PC
    store = store_fn()
    name = args.topic
    if not store.exists(name):
        return topic_not_found(name, args)
    rep = PC.summarize(store.dir(name))
    if getattr(args, "json", False):
        print(json.dumps({"topic": name, **rep}, ensure_ascii=False, indent=1))
    else:
        print(f"Topic：{name}")
        print(PC.format_report(rep))
    return 0
