#!/usr/bin/env python3
"""flow CLI —— v3 流程的命令行入口。

子命令
------
    run [--topic NAME] [--steps N]   推进一步（或指定 topic）
    run --loop                       常驻循环（systemd 用）：认领跨引擎租约、
                                     认急停旗、写心跳，空转间隔看面板 flow.tick_s
    submit "目标" [--origin human|external|manager|autonomous]
    brief NAME [--json]              看/补建任务书：系统如何理解目标与验收标准
    result NAME [--json]             看交付结果卡：产物/验证/评分卡/限制/下一步
    status                           系统总览（与外部 Hermes 看到的一致）
    topics [--phase P]                topic 列表
    workstreams NAME                 某 topic 的工作流
    delivery [NAME|--all]            交付物集中：~/deliverables/<topic>/（含回填）
    deliveries                       外部回执箱：列出/补发/投递/确认
    handoff TASK_ID [--seq N]        读交接包
    gates [list|scan|approve|reject] 闸门候选：同错成闸队列（人工审批，不改冻结区）
    decisions TOPIC [--write]         从账本派生 DECISIONS.md / decisions.tsv
    verify-skill init|check|prove   项目级验证技能（.agent-stack/verify）脚手架/校验/自证
    cost TOPIC [--json]              阶段成本分账：生成/验证/返工 token（尝试账本只读派生）
    phases                           打印阶段机（调试用）
    quad-escalations TOPIC [UNIT]    查看 Quad 失败升级与决议状态
    quad-escalation-resolve          受控保留失败或重开 Quad Unit

为什么不做成"一次跑完"
--------------------
`run` 每次只推一步。conductor 是串行推进器，它在每步之间要检查 P0、
要写心跳、要让出 CPU。一个"跑到结束"的 CLI 会把这三件事全绕过去，
而且一旦卡住就没有中间状态可看。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "src"))
sys.path.insert(0, str(_ROOT / "scripts"))

from agent_stack.ports import exec as PEXEC  # noqa: E402  # 唯一执行实现
from agent_stack.ports import state as PSTATE  # noqa: E402  # 唯一状态实现


def _store():
    from agent_stack.store.topic import TopicStore
    return TopicStore()


# 常驻循环段迁 scripts/flow_loop.py（due 等 scripts 模块决定它住 scripts）；
# 再导出保名字/patch 面：测试与 cmd_run 经本模块全局取用。
from flow_loop import (  # noqa: E402,F401
    LIFE,
    NEEDS_HUMAN,
    _clock_ready,
    _escalate_failed,
    _idle_maintenance,
    _log,
    _loop,
    _loop_preflight,
    _make_busy_maintenance,
    _topic_tally,
)

from flow_methods import (  # noqa: E402
    cmd_gates,
    cmd_verify_skill,
    cmd_cost as _cmd_cost_impl,
    cmd_decisions as _cmd_decisions_impl,
)


def cmd_decisions(args) -> int:
    return _cmd_decisions_impl(args, store_fn=_store,
                               topic_not_found=_topic_not_found)


def cmd_cost(args) -> int:
    return _cmd_cost_impl(args, store_fn=_store,
                          topic_not_found=_topic_not_found)


def _lease_refusal(args) -> int:
    """租约被常驻推进器占着时的拒绝：给真实下一步，不裸抛 why。"""
    from agent_stack.apps.user_error import UserError
    return _fail(UserError(
        code="invalid_state",
        what="已有推进器在开车，单次推进不启动（不会双跑）",
        why="已有推进器在开车：跨引擎租约被常驻推进器持有，它会自动接手推进",
        next_cmd="python3 scripts/flow.py cockpit（看它推进到哪）；"
                 "确要手动推先停常驻："
                 "systemctl --user stop agent-flow"), args,
        extra={"topic": getattr(args, "topic", "")})


def cmd_run(args) -> int:
    from agent_stack.flow import runner as R
    from agent_stack.ops import loopd as LOOPD
    st = _store()

    if args.loop:
        return _loop(st)

    # 单次 CLI 推进与常驻循环是同一种"司机"：先看急停旗、再认租约
    # （ADR-0002：所有推进入口必须先拿租约，绕过租约的脚本视为 bug）。
    # 常驻循环在跑时把活让给它——两个进程同时推同一批 topic 会各起一条
    # 会话、互相覆盖相位；急停旗在时谁都不接活（halt 对 CLI 同样成立）。
    if LOOPD.halted():
        from agent_stack.apps.user_error import UserError
        return _fail(UserError(
            code="invalid_state",
            what="系统处于急停状态，run 不接活",
            why="急停旗在（life/HALTED）",
            next_cmd="agent-stack resume（解除急停并恢复推进器）"
                     "后重跑本命令"), args)

    # 后端缺失时明确报错，不进推进器制造 phase=running 假象（会话必死、
    # 只会烧 infra 连败计数）。顺序在急停/legacy/租约之后：那些显式
    # 拒绝的原因更具体，不被后端问题掩盖。常驻 --loop 不拦：等后端恢复。
    def _backend_refusal() -> bool:
        from agent_stack.agents import shell as SHELL
        backend = SHELL.backend_status()
        if backend["ok"]:
            return False
        from agent_stack.apps.user_error import UserError
        _fail(UserError(
            code="backend_unavailable",
            what="agent 后端不可用，拒绝推进（不制造假 running）",
            why=str(backend["why"]),
            next_cmd=str(backend["hint"])
                     or "python3 scripts/flow.py setup --init"), args,
            extra={"topic": args.topic, "backend": backend,
                   "hint": backend["hint"]})
        return True

    if args.topic:
        if not st.exists(args.topic):
            # 不存在 ≠ legacy：store.load 对不存在返回 phase=legacy
            # 占位，先查 exists 才不会把拼错名字误报成引擎退役。
            return _topic_not_found(args.topic, args)
        topic = st.load(args.topic)
        from agent_stack.flow import engine_router as ENGINE
        engine = ENGINE.engine_of(topic)
        if engine != "quad":
            # 经典相位机已整体拆除（见 CHANGELOG）：旧 topic 只剩账本，
            # 没有推进器。旧代码在这里调已删除的 R.run_topic 会炸
            # AttributeError——显式说清，不给假入口。
            from agent_stack.apps.user_error import UserError
            return _fail(UserError(
                code="invalid_state",
                what=f"任务 {args.topic} 是 legacy 任务，没有推进器",
                why="legacy 引擎已退役删除（Quad 为唯一引擎），"
                    "该 topic 只保留账本",
                next_cmd='python3 scripts/flow.py submit "<原目标>"'
                         "（以 Quad 重新提交）"), args,
                extra={"topic": args.topic})
        lease = LOOPD.acquire("flow-cli", log=_log)
        if lease is None:
            return _lease_refusal(args)
        try:
            if _backend_refusal():
                return 1
            from agent_stack.flow import quad_runner
            quad_runner.run_once(args.topic, max_steps=args.steps or 40,
                                 topics=st)
            after = st.load(args.topic)
        finally:
            lease.close()
        print(json.dumps({"topic": after.name, "phase": after.phase},
                         ensure_ascii=False))
        return 0

    lease = LOOPD.acquire("flow-cli", log=_log)
    if lease is None:
        return _lease_refusal(args)
    try:
        if _backend_refusal():
            return 1
        out = R.run_once(store=st, log=_log,
                         limits={"max_steps": args.steps} if args.steps else None)
    finally:
        lease.close()
    if not out:
        print(json.dumps({"ok": True, "note": "没有待推进的 topic"},
                         ensure_ascii=False))
        return 0
    print(json.dumps([{"topic": n, "phase": p} for n, p in out],
                     ensure_ascii=False))
    return 0


def _is_interactive_cli(args) -> bool:
    """是否按人类交互模式输出（tty 且未显式 --json）；判不了按机器输出。"""
    try:
        return bool(sys.stdout.isatty()) and not getattr(args, "json", False)
    except Exception:  # noqa: BLE001  # noqa: swallow（判不了 tty 就按机器输出，脚本解析不受影响）
        return False


def _fail(err, args=None, extra: dict | None = None) -> int:
    """用户可见错误的统一出口（老命令与人话动词同契约）。

    人读模式（tty 且未 --json）打三段人话到 stderr；机器模式打
    结构化 JSON（含 error.code/what/why/next），并保留旧顶层
    ``why``/``next`` 字段兼容既有脚本解析。返回契约退出码。
    """
    payload = err.to_dict()
    payload["why"] = err.why or err.what
    payload["next"] = err.next_cmd
    if extra:
        payload.update(extra)
    if _is_interactive_cli(args):
        print(err.render(), file=sys.stderr)
    else:
        print(json.dumps(payload, ensure_ascii=False))
    return err.exit_code


def _topic_not_found(name: str, args=None) -> int:
    from agent_stack.apps.user_error import not_found
    return _fail(not_found(
        "任务", name,
        list_cmd="python3 scripts/flow.py cockpit"
                 "（先看任务列表，确认名字）"), args)


def _daemon_start_hint() -> str:
    """平台感知的常驻推进器启动命令（S3b：Linux systemd/macOS launchd/
    Windows 任务计划）；服务层不可用时退回 Linux 文案。"""
    try:
        from agent_stack.ops.loopd import service_remedy
        return service_remedy("start", "agent-flow")
    except Exception:  # noqa: BLE001  # noqa: swallow（服务层不可用时退回 systemctl 文案，只影响提示文字不影响功能）
        return "systemctl --user start agent-flow"


def _submit_advance(topic_name: str) -> dict:
    """受理后给用户的推进路径说明（run/daemon/result/note）。"""
    return {
        "run": f"python3 scripts/flow.py run --topic {topic_name}",
        "daemon": "python3 scripts/flow.py run --loop"
                  f"（或 {_daemon_start_hint()}）",
        "result": f"agent-stack result {topic_name}",
        "note": "常驻 daemon 在跑时会自动接手推进；单次 run 推进一轮"
                "（租约被 daemon 占时 run 会明确拒绝，不会双跑）",
    }


def _build_submit_payload(args, r, brief: dict, brief_path: str,
                          backend: dict, advance: dict) -> dict:
    """受理结果的机器可读 payload；后端不可用时附带 error 与修法线索。"""
    payload = {"ok": bool(backend["ok"]), "topic": r.topic.name,
               "phase": r.topic.phase, "priority": r.priority,
               "preempted": r.preempted, "brief": brief,
               "brief_path": brief_path, "backend": backend,
               "advance": advance,
               "next": advance["run"] if backend["ok"] else backend["hint"]}
    if not backend["ok"]:
        payload["error"] = (f"agent 后端不可用，topic 已受理（phase="
                            f"{r.topic.phase}）但不会推进：{backend['why']}")
    return payload


def _print_submit_human(payload: dict, args, brief: dict,
                        brief_path: str, advance: dict) -> int:
    """交互模式打印受理结果；后端不可用返回 1，否则 0。"""
    backend = payload["backend"]
    if not backend["ok"]:
        print(f"✗ 已受理但无法推进：{payload['topic']}"
              f"（phase={payload['phase']}）")
        print(f"  原因：{backend['why']}")
        print(f"  修法：{backend['hint']}")
        print(f"  修好后推进：{advance['run']}")
        print(f"  或常驻推进：{advance['daemon']}")
        return 1
    print(f"✓ 已受理：{payload['topic']}（phase={payload['phase']}，尚未推进）")
    print(f"  目标：{args.goal}")
    if brief:
        names = "、".join(x.get("name") or x.get("id") or ""
                          for x in (brief.get("deliverables") or [])[:6])
        print(f"  任务书：{brief_path}")
        print(f"          类型 {brief.get('task_type') or 'general'} · "
              f"交付物 {brief.get('deliverable_count', 0)} 项"
              + (f"（{names}）" if names else ""))
    print(f"  推进一轮：{advance['run']}")
    print(f"  常驻推进：{advance['daemon']}（已在跑则自动接手）")
    print(f"  看系统如何理解目标：agent-stack brief {payload['topic']}")
    print(f"  看进度：agent-stack topic status {payload['topic']}")
    print(f"  完成后看结果卡：agent-stack result {payload['topic']}")
    return 0


def cmd_submit(args) -> int:
    from agent_stack.flow import intake
    from agent_stack.flow import task_brief as TB
    from agent_stack.contracts import Origin
    origin = args.origin
    if origin not in {x.value for x in Origin}:
        from agent_stack.apps.user_error import invalid_choice
        return _fail(invalid_choice(
            "来源 --origin ", origin,
            sorted(x.value for x in Origin)), args)
    store = _store()
    r = intake.submit(args.goal, origin=origin, skip_complexity_gate=args.force,
                      submitted_by=args.by or os.environ.get("USER", "cli"),
                      channel="cli", name=args.name or "", store=store)
    tags = getattr(args, "tag", None)
    target = getattr(args, "target", None)
    max_iter = getattr(args, "max_iterations", None)
    if tags or target is not None or max_iter is not None:
        from agent_stack.flow import improvement as IMP
        IMP.configure_project(
            store, r.topic.name, tags=tags, target=target,
            max_iterations=max_iter,
            enabled=True if tags and IMP._enable_tag(tags) else None)
    brief = TB.summary(store, r.topic.name)
    brief_path = str(store.dir(r.topic.name) / TB.BRIEF_MD)
    # 首次使用闭环：受理 ≠ 在跑。明确给出推进路径（单次 run / 常驻
    # daemon），并当场检查 agent 后端是否可用——后端缺失时明确报错
    # （ok=False + rc=1 + 修法），不让用户对着 phase=received 猜，
    # 更不伪造 running。
    from agent_stack.agents import shell as SHELL
    backend = SHELL.backend_status()
    advance = _submit_advance(r.topic.name)
    payload = _build_submit_payload(
        args, r, brief, brief_path, backend, advance)

    if not _is_interactive_cli(args):
        print(json.dumps(payload, ensure_ascii=False))
        return 0 if backend["ok"] else 1
    return _print_submit_human(payload, args, brief, brief_path, advance)


def cmd_improve(args) -> int:
    """设置/查看项目持续改进（RSI）标签与目标，或手动推进下一版。"""
    from agent_stack.flow import improvement as IMP
    store = _store()
    if not store.exists(args.topic):
        return _topic_not_found(args.topic)
    changed = bool(
        args.tag is not None or args.target is not None
        or args.max_iterations is not None or args.off or args.on)
    if changed:
        enabled = False if args.off else (True if args.on else None)
        IMP.configure_project(
            store, args.topic, tags=args.tag, target=args.target,
            max_iterations=args.max_iterations, enabled=enabled)
    advanced = None
    if args.advance:
        advanced = IMP.on_topic_finalized(store, args.topic)
    info = IMP.status(store, args.topic)
    if advanced:
        info["advance"] = advanced
    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=1))
        return 0
    print(f"项目：{info['project']} ｜ 持续改进："
          f"{'开' if info['enabled'] else '关'}")
    print(f"  标签：{'、'.join(info['tags']) or '（无）'}")
    print(f"  目标：{info['target'] or '—'}")
    print(f"  版本上限：{info['max_iterations']} ｜ 在飞："
          f"{info['active_topic'] or '—'}")
    for it in info["iterations"]:
        print(f"  - {it.get('version')} {it.get('topic')} "
              f"[{it.get('status')}] -> {it.get('delivery_dir')}")
    if advanced:
        print(f"  推进结果：{json.dumps(advanced, ensure_ascii=False)}")
    return 0


def cmd_brief(args) -> int:
    """查看（必要时补建）任务书：系统如何理解目标与验收标准。"""
    from agent_stack.contracts.brief import brief_to_markdown
    from agent_stack.flow import task_brief as TB
    store = _store()
    name = args.name
    if not store.exists(name):
        return _topic_not_found(name, args)
    brief = TB.load_brief(store, name) or TB.ensure_brief(store, name)
    if args.json:
        print(json.dumps({"ok": True, "topic": name, "brief": brief,
                          "path": str(TB.brief_path(store, name))},
                         ensure_ascii=False, indent=1))
        return 0
    print(brief_to_markdown(brief))
    print(f"任务书文件：{TB.brief_path(store, name)}")
    return 0


def cmd_result(args) -> int:
    """统一结果卡：目标理解 / 交付物 / 验证 / 评分卡 / 限制 / 下一步。"""
    from agent_stack.flow import delivery_standard as DS
    store = _store()
    name = args.name
    if not store.exists(name):
        return _topic_not_found(name, args)
    card = DS.result_card(store, name)
    if args.json:
        print(json.dumps(card, ensure_ascii=False, indent=1))
        return 0
    print(DS.render_result_md(card))
    return 0


def cmd_retry(args) -> int:
    """把人处理过的判死 topic 放回流程。规则都在 `intake.retry` 里。"""
    if not _store().exists(args.name):
        return _topic_not_found(args.name, args)
    from agent_stack.flow import intake
    ok, why = intake.retry(_store(), args.name, phase=args.phase or "",
                           by=args.by or os.environ.get("USER", "cli"),
                           note=args.note)
    print(json.dumps({"ok": ok, "topic": args.name,
                      "phase": why if ok else "",
                      "why": "" if ok else why}, ensure_ascii=False))
    return 0 if ok else 1


def cmd_reorder(args) -> int:
    """同优先级队列内调序：--off 恢复 FIFO，默认提前到同档最前。"""
    store = _store()
    if not store.exists(args.name):
        return _topic_not_found(args.name, args)
    t = store.load(args.name)
    if t.phase in ("closed", "failed", "legacy"):
        from agent_stack.apps.user_error import UserError
        return _fail(UserError(
            code="invalid_state",
            what=f"任务 {args.name} 不在队列里，无法调序",
            why=f"当前 phase={t.phase}（只有排队/在飞任务可调序）",
            next_cmd="python3 scripts/flow.py cockpit（看任务状态）"),
            args)
    store.boost(args.name, on=not args.off)
    store.append_event(args.name, {"event": "queue.boosted" if not args.off
                                   else "queue.restored", "who": "cli"})
    pos = next((i for i, x in enumerate(store.open_topics())
                if x.name == args.name), None)
    print(json.dumps({"ok": True, "topic": args.name,
                      "queue_pos": pos,
                      "queue": [x.name for x in store.open_topics()[:6]]},
                     ensure_ascii=False))
    return 0


def cmd_intervene(args) -> int:
    """人给一个 topic 补一句话。规则在 `flow.intervention.submit`。"""
    if not _store().exists(args.topic):
        return _topic_not_found(args.topic, args)
    from agent_stack.flow import intervention as IV
    iv = IV.submit(_store(), args.topic, scope=args.scope,
                   prompt=args.prompt, target=args.target or "",
                   author=args.by or os.environ.get("USER", "cli"),
                   mode=args.mode)
    ok = not iv.error
    print(json.dumps({"ok": ok, "id": iv.id, "topic": iv.topic,
                      "scope": iv.scope, "target": iv.target,
                      "mode": iv.mode, "why": iv.error}, ensure_ascii=False))
    return 0 if ok else 1


def cmd_quad_pause(args) -> int:
    from agent_stack.flow import quad_intervention as QI
    try:
        out = QI.request_pause(_store(), args.topic, args.unit,
                               instruction=args.instruction,
                               request_id=args.request_id or "",
                               who=args.by or os.environ.get("USER", "cli"))
    except (QI.QuadInterventionError, OSError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "topic": args.topic, "unit_id": args.unit,
                          "why": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_quad_resume(args) -> int:
    from agent_stack.flow import quad_intervention as QI
    try:
        out = QI.resume(_store(), args.topic, args.unit, request_id=args.request_id,
                        expected_epoch=args.expected_epoch, steer=args.steer,
                        who=args.by or os.environ.get("USER", "cli"))
    except (QI.QuadInterventionError, OSError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "topic": args.topic, "unit_id": args.unit,
                          "why": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_quad_escalations(args) -> int:
    from agent_stack.flow import quad_escalation as QE
    try:
        out = QE.list_topic(_store(), args.topic)
        if args.unit:
            out["escalations"] = [x for x in out["escalations"]
                                  if x["unit_id"] == args.unit]
    except (QE.QuadEscalationError, OSError, RuntimeError, KeyError) as exc:
        print(json.dumps({"ok": False, "topic": args.topic,
                          "why": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_quad_escalation_resolve(args) -> int:
    from agent_stack.flow import quad_escalation as QE
    try:
        out = QE.resolve(
            _store(), args.topic, args.unit, args.escalation_id,
            decision=args.decision, request_id=args.request_id,
            expected_rev=args.expected_rev, expected_epoch=args.expected_epoch,
            reason=args.reason, evidence=list(args.evidence or []),
            who=args.by or os.environ.get("USER", "cli"))
    except (QE.QuadEscalationError, OSError, RuntimeError, KeyError) as exc:
        print(json.dumps({"ok": False, "topic": args.topic, "unit_id": args.unit,
                          "escalation_id": args.escalation_id,
                          "why": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(out, ensure_ascii=False))
    return 0


def cmd_interventions(args) -> int:
    if not _store().exists(args.topic):
        return _topic_not_found(args.topic, args)
    from agent_stack.flow import intervention as IV
    print(json.dumps(IV.summary(_store(), args.topic), ensure_ascii=False))
    return 0


def cmd_status(args) -> int:
    from agent_stack.gateways import external as EXT
    print(EXT.as_json(EXT.status(store=_store())))
    return 0


def cmd_topics(args) -> int:
    from agent_stack.gateways import external as EXT
    print(EXT.as_json(EXT.topics(store=_store(), phase=args.phase or "")))
    return 0


def cmd_workstreams(args) -> int:
    if not _store().exists(args.name):
        return _topic_not_found(args.name, args)
    from agent_stack.gateways import external as EXT
    r = EXT.workstreams(args.name, store=_store())
    print(EXT.as_json(r))
    return 0 if r.get("ok") else 1


def cmd_delivery(args) -> int:
    """交付物集中地：每个项目一个文件夹（README / report.md / files / manifest）。

    `--all` 回填全部 closed topic（`--force` 连已有的重收）。单项目时默认只
    收 closed；`--force` 允许把在飞项目当前产物做个快照，便于开箱查看。
    """
    from agent_stack.flow import deliverables as DLV
    store = _store()
    if args.all:
        n = DLV.backfill(store, force=args.force, log=_log)
        idx = DLV.rebuild_index()
        print(json.dumps({"ok": True, "collected": n,
                          "root": str(DLV.root()), "deliveries": idx["count"]},
                         ensure_ascii=False))
        return 0
    name = str(args.name or "").strip()
    if not name:
        from agent_stack.apps.user_error import UserError
        return _fail(UserError(
            code="usage", what="delivery 缺少任务名",
            why="单项目收集要给 topic 名，或 --all 回填全部",
            next_cmd="python3 scripts/flow.py delivery <topic>"
                     "（或 delivery --all）"), args)
    if not store.exists(name):
        return _topic_not_found(name, args)
    if store.load(name).phase != "closed" and not args.force:
        from agent_stack.apps.user_error import UserError
        return _fail(UserError(
            code="invalid_state",
            what=f"任务 {name} 还没交付，不能收集交付物",
            why=f"当前 phase={store.load(name).phase}（未 closed）",
            next_cmd=f"python3 scripts/flow.py cockpit {name}"
                     "（看进度）；要收集当前快照加 --force"), args)
    m = DLV.collect(store, name, log=_log)
    if m is None:
        from agent_stack.apps.user_error import UserError
        return _fail(UserError(
            code="invalid_state",
            what=f"任务 {name} 没有 workspace，无法收集交付物",
            why="工作区目录不存在（可能已被清理）",
            next_cmd=f"python3 scripts/flow.py result {name}"
                     "（看结果卡与已有产物）"), args)
    print(json.dumps({"ok": True, "topic": name,
                      "dir": str(DLV.delivery_dir(name)),
                      "files": len(m.get("files") or []),
                      "missing": len(m.get("missing") or []),
                      "bytes": sum(int(f.get("bytes") or 0)
                                   for f in (m.get("files") or []))},
                     ensure_ascii=False))
    return 0


def cmd_deliveries(args) -> int:
    """外部回执箱：列出 / 强制收口 / 投递到期 / 确认。"""
    from agent_stack.store import delivery_outbox as OUTBOX
    from agent_stack.flow import delivery_dispatch as DD
    store = _store()
    if args.dispatch:
        out = DD.dispatch_due(store, limit=int(args.limit or 16))
        print(json.dumps(out, ensure_ascii=False))
        return 0
    if getattr(args, "redrive", ""):
        try:
            row = OUTBOX.redrive(args.redrive)
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)},
                             ensure_ascii=False))
            return 1
        print(json.dumps({"ok": True, "delivery": row}, ensure_ascii=False))
        return 0
    if getattr(args, "dead", False):
        rows = OUTBOX.dead_letters(limit=int(args.limit or 50))
        print(json.dumps({"ok": True, "count": len(rows), "dead": rows,
                          "stats": OUTBOX.stats()},
                         ensure_ascii=False, indent=1))
        return 0
    if args.ack:
        try:
            row = OUTBOX.ack(args.ack, by=args.by or "cli")
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)},
                             ensure_ascii=False))
            return 1
        print(json.dumps({"ok": True, "delivery": row}, ensure_ascii=False))
        return 0
    if args.finalize:
        try:
            row = DD.finalize_topic(store, args.finalize, force=True)
        except Exception as exc:  # noqa: BLE001
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                             ensure_ascii=False))
            return 1
        print(json.dumps({"ok": bool(row), "delivery": row},
                         ensure_ascii=False))
        return 0 if row else 1
    rows = OUTBOX.list(state=args.state or "", reply_to=args.reply_to or "",
                       topic=args.topic or "", limit=int(args.limit or 50))
    print(json.dumps({"ok": True, "count": len(rows), "deliveries": rows,
                      "stats": OUTBOX.stats()},
                     ensure_ascii=False, indent=1))
    return 0


def cmd_handoff(args) -> int:
    from agent_stack.gateways import external as EXT
    r = EXT.handoff(args.task_id, seq=args.seq or 0)
    if not r.get("ok"):
        print(r.get("error", "没有交接包"), file=sys.stderr)
        return 1
    print(r["markdown"])
    return 0


def cmd_phases(args) -> int:
    from agent_stack.contracts import PHASE_ORDER, TopicPhase
    from agent_stack.contracts.unit import QuadPhase
    print("Topic 生命周期（Quad 唯一引擎；实际推进在内部 Unit 树）：")
    for p in PHASE_ORDER:
        print(f"  {p.value:14s}")
    for p in (TopicPhase.PAUSED, TopicPhase.FAILED, TopicPhase.QUARANTINED):
        out = ("← intake.resume_paused 自动恢复（冷却 + 抢占者是否在场两道闸）"
               if p is TopicPhase.PAUSED else
               "← flow retry <topic> 由人放回" if p is TopicPhase.FAILED else
               "← flow quad-escalation-resolve 决议放行")
        print(f"  {p.value:14s} → （旁路，不自动推进）{out}")
    labels = {
        QuadPhase.INIT: "新建，等待首个推进步",
        QuadPhase.MICRO_PLANNING: "微观规划（C1）",
        QuadPhase.EXPLORING: "探索/调查",
        QuadPhase.EXECUTING: "执行任务（可动态委派后恢复）",
        QuadPhase.AGGREGATING: "阶段/最终汇总（C3）",
        QuadPhase.MACRO_PLANNING: "宏观规划/拆分/收尾（C4）",
        QuadPhase.WAITING_CHILDREN: "等待子 Unit 完成并整合",
        QuadPhase.COMPLETED: "完成",
        QuadPhase.FAILED: "失败（可升级/重开）",
    }
    print("\nUnit 九态（C1/C2/E1/C3/C4/F1 闸门在状态转换内执行）：")
    for p in QuadPhase:
        print(f"  {p.value:18s} {labels.get(p, '')}")
    return 0


def cmd_strategy(args) -> int:
    from agent_stack.flow import strategy as S
    store = _store()
    if args.propose:
        r = S.propose(store, log=_log)
    elif args.accept:
        r = S.accept(store, args.accept, who="cli")
    elif args.dismiss:
        r = S.dismiss(args.dismiss, who="cli")
    else:
        r = S.status()
    print(json.dumps(r, ensure_ascii=False, indent=1))
    return 0 if not r.get("error") else 1


def cmd_outbox(args) -> int:
    from agent_stack.store.outbox import Outbox
    box = Outbox(_store())
    if args.decision:
        if not args.topic or not args.item:
            raise ValueError("审批必须指定 --topic 和 --item")
        data = box.decide(args.topic, args.item, approved=args.decision == "approve")
    else:
        data = box.list(args.topic)
    print(json.dumps(data, ensure_ascii=False, indent=1))
    return 0


# ── 人话入口（产品面）：驾驶舱 / 盯进度 / 暂停恢复 / 补要求 / 上手 ──
# 内部命令（quad-pause 等）保留给脚本与调试；人只记这组动词：
# setup / submit / cockpit / watch / pause / resume / steer / result。
# 错误统一走 UserError：发生了什么 + 原因 + 下一步，不甩堆栈。

def _human_error(exc, args) -> int:
    from agent_stack.apps.user_error import UserError, from_exception
    err = exc if isinstance(exc, UserError) else from_exception(
        exc, what="操作没完成",
        next_cmd="python3 scripts/flow.py cockpit")
    if getattr(args, "json", False):
        print(err.render_json())
    else:
        print(err.render(), file=sys.stderr)
    return err.exit_code


def cmd_cockpit(args) -> int:
    from agent_stack.apps import cockpit as CK
    try:
        if args.topic:
            view = CK.task_snapshot(_store(), args.topic)
            print(json.dumps(view, ensure_ascii=False, indent=1)
                  if args.json else CK.render_task(view))
        else:
            snap = CK.snapshot(_store(), include_done=args.all)
            print(json.dumps(snap, ensure_ascii=False, indent=1)
                  if args.json else CK.render(snap))
        return 0
    except Exception as exc:  # noqa: BLE001  # 用户面边界：收敛成 UserError
        return _human_error(exc, args)


#: 推进器心跳新鲜阈值：Beat 每 30s 写一次，3 个周期没心跳按
#: 「没人开车」提示（只提示不判死，supervisor 的停滞判定另算）。
DRIVER_HEARTBEAT_FRESH_S = 90.0


def _driver_warning(topic: str, view: dict, *, now: float | None = None,
                    heartbeat: Path | None = None) -> str:
    """watch 首帧的推进器显形：没人开车时明说，不无限静默等。

    判定只用真信号：急停旗（loopd.halted）与推进器心跳文件
    （loopd.heartbeat_path，Beat 每 30s 写 ts）。心跳新鲜 → 有人
    开车，返回空串；急停/心跳缺失/心跳太旧 → 警告行带真实下一步。
    任务已终态/待人决定时不警告（watch 马上退出）。判定失败按
    「没看到心跳」如实说，不伪造有人开车。
    """
    import time as _time
    state = str((view.get("state") or {}).get("code") or "")
    if state not in ("queued", "running", "blocked"):
        return ""
    try:
        from agent_stack.ops import loopd as LOOPD
        if LOOPD.halted():
            return ("⚠ 系统处于急停状态（life/HALTED）：任务不会推进。"
                    "恢复：agent-stack resume")
        path = heartbeat or LOOPD.heartbeat_path()
        body = json.loads(path.read_text(encoding="utf-8"))
        age = (now if now is not None else _time.time()) - float(body["ts"])
    except Exception:  # noqa: swallow（心跳读不到=没看到推进器，如实提示）
        age = None
    if age is not None and age <= DRIVER_HEARTBEAT_FRESH_S:
        return ""
    seen = ("没看到推进器心跳" if age is None
            else f"推进器心跳已 {int(age)} 秒没更新")
    warn = (f"⚠ {seen}：任务不会自己动，watch 只会一直等。"
            f"手动推进一轮：python3 scripts/flow.py run --topic {topic}；"
            "或常驻推进：python3 scripts/flow.py run --loop"
            "（systemd：systemctl --user start agent-flow）")
    fresh = view.get("freshness") or {}
    if fresh.get("stale"):
        warn += (f"；且任务已长时间无更新"
                 f"（上次 {fresh.get('updated_at') or '未知'}）")
    return warn


def cmd_watch(args) -> int:
    """盯着一个任务推进：状态变化才打印新一行；终态/需人决定时退出。

    退出码：0 完成，1 失败，3 需要你决定，4 超时仍在推进。
    """
    import time as _time
    from agent_stack.apps import cockpit as CK
    store = _store()
    last = ""
    polls = 0
    warned = False
    while True:
        try:
            view = CK.task_snapshot(store, args.topic)
        except Exception as exc:  # noqa: BLE001  # 用户面边界
            return _human_error(exc, args)
        if not warned:
            warned = True
            warning = _driver_warning(args.topic, view)
            if warning:
                # stderr：不污染 --json 的 stdout 机器通道；
                # 退出码契约（0/1/3/4）不变。
                print(warning, file=sys.stderr, flush=True)
        line = view["headline"]
        if line != last:
            print(CK.render_task(view) if not args.json else
                  json.dumps(view, ensure_ascii=False), flush=True)
            last = line
        state = view["state"]["code"]
        if state == "done":
            return 0
        if state == "failed":
            return 1
        if state == "needs_you":
            return 3
        polls += 1
        if args.polls and polls >= args.polls:
            return 4
        _time.sleep(max(0.2, float(args.interval)))


def cmd_pause(args) -> int:
    from agent_stack.apps import cockpit as CK
    try:
        out = CK.pause_task(_store(), args.topic,
                            instruction=args.instruction,
                            who=args.by or os.environ.get("USER", "human"))
    except Exception as exc:  # noqa: BLE001  # 用户面边界
        return _human_error(exc, args)
    if args.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(f"✓ 已请求暂停 {args.topic}"
              + ("（带新要求，恢复时按新要求重规划）"
                 if args.instruction else "（安全点停下，恢复后原地继续）"))
        print(f"  恢复：{out['next']}")
    return 0


def cmd_resume(args) -> int:
    from agent_stack.apps import cockpit as CK
    try:
        out = CK.resume_task(_store(), args.topic, steer=args.steer,
                             who=args.by or os.environ.get("USER", "human"))
    except Exception as exc:  # noqa: BLE001  # 用户面边界
        return _human_error(exc, args)
    if args.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(f"✓ 已恢复 {args.topic}")
        print(f"  盯进度：{out['next']}")
    return 0


def cmd_steer(args) -> int:
    from agent_stack.apps import cockpit as CK
    try:
        out = CK.steer_task(_store(), args.topic, args.message,
                            who=args.by or os.environ.get("USER", "human"))
    except Exception as exc:  # noqa: BLE001  # 用户面边界
        return _human_error(exc, args)
    if args.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(f"✓ 要求已送达 {args.topic}：{out['note']}")
        print(f"  盯进度：{out['next']}")
    return 0


def cmd_ask(args) -> int:
    from agent_stack.apps import decision as DC
    from agent_stack.runtime.paths import life_dir
    options = []
    for raw in args.option or []:
        label, _, effect = str(raw).partition(":")
        options.append({"label": label.strip(),
                        "effect": effect.strip()})
    try:
        out = DC.ask(life_dir(), question=args.question,
                     options=options,
                     default_if_no_decision=args.default,
                     topic=args.topic, deadline=args.deadline or None,
                     who=args.by or os.environ.get("USER", "human"))
    except Exception as exc:  # noqa: BLE001  # 用户面边界
        return _human_error(exc, args)
    print(json.dumps(out, ensure_ascii=False) if args.json
          else f"✓ 决策请求已进入待决定队列：{out.get('question', '')}")
    return 0


def cmd_amend(args) -> int:
    from agent_stack.apps import amendment as AM
    try:
        out = AM.amend(_store(), args.topic, goal=args.goal,
                       constraint=args.constraint, reason=args.reason,
                       who=args.by or os.environ.get("USER", "human"))
    except Exception as exc:  # noqa: BLE001  # 用户面边界
        return _human_error(exc, args)
    if args.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(f"✓ {out['note']}")
        print(f"  下一步：{out['next']}")
    return 0


def cmd_accept(args) -> int:
    from agent_stack.apps import acceptance as AC
    try:
        out = AC.accept(_store(), args.topic, note=args.note,
                        who=args.by or os.environ.get("USER", "human"))
    except Exception as exc:  # noqa: BLE001  # 用户面边界
        return _human_error(exc, args)
    print(json.dumps(out, ensure_ascii=False) if args.json
          else f"✓ 已验收 {args.topic}（收据已落账）")
    return 0


def cmd_reject(args) -> int:
    from agent_stack.apps import acceptance as AC
    try:
        out = AC.reject(_store(), args.topic, reason=args.reason,
                        who=args.by or os.environ.get("USER", "human"))
    except Exception as exc:  # noqa: BLE001  # 用户面边界
        return _human_error(exc, args)
    if args.json:
        print(json.dumps(out, ensure_ascii=False))
    else:
        print(f"✓ 已打回 {args.topic}，返工任务 {out['rework_task']} 已立项"
              "（链接原交付，在原成果上修正）")
        print(f"  盯返工：{out.get('next', '')}")
    return 0


def cmd_setup(args) -> int:
    if getattr(args, "init", False):
        from agent_stack.apps import onboarding as OB
        from agent_stack.runtime.paths import life_dir
        from agent_stack.store.topic import TopicStore
        out = OB.init_minimal(topics_root=TopicStore().root,
                              life_dir=life_dir())
        if args.json:
            print(json.dumps(out, ensure_ascii=False))
        else:
            for st in out["steps"]:
                print(f"  [{st['result']}] {st['step']}：{st['detail']}")
            print(out["verdict"])
            if out["next_step"]:
                print(f"  下一步：{out['next_step']['cmd']}")
        return 0 if out["ready"] else 1
    return _cmd_setup_check(args)


def _cmd_setup_check(args) -> int:
    from agent_stack.apps import onboarding as OB
    report = OB.quick_check()
    print(json.dumps(report, ensure_ascii=False, indent=1)
          if args.json else OB.render(report))
    return 0 if report["ready"] else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="flow", description="agent-stack v3 流程")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="推进一步")
    p.add_argument("--topic", default="")
    p.add_argument("--steps", type=int, default=0)
    p.add_argument("--loop", action="store_true",
                   help="常驻循环（给 systemd）：先认领跨引擎租约，空转间隔看面板 flow.tick_s")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("submit", help="提交目标")
    p.add_argument("--force", action="store_true", help="跳过复杂度闸门（简单目标直接给 Hermes）")
    p.add_argument("--json", action="store_true", help="机器可读输出（非终端默认）")
    p.add_argument("goal")
    p.add_argument("--origin", default="human")
    p.add_argument("--by", default="")
    p.add_argument("--name", default="")
    p.add_argument("--tag", action="append", default=None,
                   help="项目标签（可多次；rsi/improve 开启持续改进循环）")
    p.add_argument("--target", default=None,
                   help="持续改进目标（如：从可玩 demo 提升到 AAA 成熟项目）")
    p.add_argument("--max-iterations", type=int, default=None,
                   help="持续改进最多版本数")
    p.set_defaults(fn=cmd_submit)

    p = sub.add_parser("improve", help="设置项目持续改进标签/目标或推进下一版")
    p.add_argument("topic")
    p.add_argument("--tag", action="append", default=None, help="项目标签")
    p.add_argument("--target", default=None, help="提升目标描述")
    p.add_argument("--max-iterations", type=int, default=None)
    p.add_argument("--on", action="store_true", help="启用持续改进")
    p.add_argument("--off", action="store_true", help="关闭持续改进")
    p.add_argument("--advance", action="store_true",
                   help="按当前进度手动推进/补派下一版")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_improve)

    p = sub.add_parser("result", help="查看 topic 的交付结果卡（人读；--json 机器读）")
    p.add_argument("name")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_result)

    p = sub.add_parser("brief", help="查看/补建任务书：系统如何理解目标与验收标准")
    p.add_argument("name")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_brief)

    p = sub.add_parser("gates", help="闸门候选：查看/扫描同类缺陷/审批（同错成闸）")
    p.add_argument("action", nargs="?", default="list",
                   choices=["list", "scan", "approve", "reject"])
    p.add_argument("id", nargs="?", default="")
    p.add_argument("--status", default="pending",
                   choices=["pending", "approved", "rejected", "all"])
    p.add_argument("--min-count", type=int, default=2)
    p.add_argument("--by", default="")
    p.add_argument("--note", default="")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_gates)

    p = sub.add_parser("decisions", help="从账本派生 DECISIONS.md/tsv（决策/返工/人工介入）")
    p.add_argument("topic")
    p.add_argument("--write", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_decisions)

    p = sub.add_parser("cost", help="阶段成本分账：生成/验证/返工 token（只读账本）")
    p.add_argument("topic")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_cost)

    p = sub.add_parser("verify-skill", help="项目级验证技能（.agent-stack/verify）：初始化/校验/自证")
    p.add_argument("action", choices=["init", "check", "prove"])
    p.add_argument("name", nargs="?", default="")
    p.add_argument("--workspace", default=".")
    p.add_argument("--surface", default="cli")
    p.add_argument("--title", default="")
    p.add_argument("--feature", default="")
    p.add_argument("--strict", action="store_true",
                   help="prove 必须配置 mutation 负向证明，否则不算通过")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_verify_skill)

    p = sub.add_parser("retry", help="把人处理过的判死 topic 放回队列（只接 failed）")
    p.add_argument("name")
    p.add_argument("--phase", default="",
                   help="回到哪个阶段；不填就读账本里的 failed_at_phase")
    p.add_argument("--by", default="", help="谁让它重试的（进事件账）")
    p.add_argument("--note", default="", help="为什么重试（进事件账）")
    p.set_defaults(fn=cmd_retry)

    p = sub.add_parser("intervene", help="人工介入：给 topic 补一句话并重跑")
    p.add_argument("topic")
    p.add_argument("prompt")
    p.add_argument("--scope", default="topic",
                   choices=["plan", "workstream", "assembly", "final", "topic"])
    p.add_argument("--target", default="", help="scope=workstream 时的工作流 id")
    p.add_argument("--mode", default="steer", choices=["steer", "note"])
    p.add_argument("--by", default="")
    p.set_defaults(fn=cmd_intervene)

    p = sub.add_parser("reorder", help="同优先级队列内把某 topic 提前（--off 恢复 FIFO）")
    p.add_argument("name")
    p.add_argument("--off", action="store_true", help="恢复默认先进先出")
    p.set_defaults(fn=cmd_reorder)
    p = sub.add_parser("quad-pause", help="暂停 Quad Unit；带 instruction 时归档并准备重规划")
    p.add_argument("topic")
    p.add_argument("unit")
    p.add_argument("--instruction", default="")
    p.add_argument("--request-id", default="")
    p.add_argument("--by", default="")
    p.set_defaults(fn=cmd_quad_pause)

    p = sub.add_parser("quad-resume", help="恢复 Quad Unit；纯暂停原相位续跑，重规划提升 epoch")
    p.add_argument("topic")
    p.add_argument("unit")
    p.add_argument("--request-id", required=True)
    p.add_argument("--expected-epoch", type=int, required=True)
    p.add_argument("--steer", default="")
    p.add_argument("--by", default="")
    p.set_defaults(fn=cmd_quad_resume)

    p = sub.add_parser("quad-escalations", help="查看 Quad 失败升级与决议状态")
    p.add_argument("topic")
    p.add_argument("unit", nargs="?")
    p.set_defaults(fn=cmd_quad_escalations)

    p = sub.add_parser("quad-escalation-resolve", help="受控保留失败或重开 Quad Unit")
    p.add_argument("topic")
    p.add_argument("unit")
    p.add_argument("escalation_id")
    p.add_argument("--decision", choices=["reopen", "keep_failed"], required=True)
    p.add_argument("--request-id", required=True)
    p.add_argument("--expected-rev", type=int, required=True)
    p.add_argument("--expected-epoch", type=int, required=True)
    p.add_argument("--reason", required=True)
    p.add_argument("--evidence", action="append", default=[])
    p.add_argument("--by", default="")
    p.set_defaults(fn=cmd_quad_escalation_resolve)

    p = sub.add_parser("interventions", help="某 topic 的介入流水")
    p.add_argument("topic")
    p.set_defaults(fn=cmd_interventions)

    p = sub.add_parser("status", help="系统总览")
    p.set_defaults(fn=cmd_status)

    p = sub.add_parser("topics", help="topic 列表")
    p.add_argument("--phase", default="")
    p.set_defaults(fn=cmd_topics)

    p = sub.add_parser("workstreams", help="某 topic 的工作流")
    p.add_argument("name")
    p.set_defaults(fn=cmd_workstreams)

    p = sub.add_parser("delivery", help="交付物集中：每项目一个文件夹（可回填）")
    p.add_argument("name", nargs="?", default="")
    p.add_argument("--all", action="store_true", help="回填全部已交付 topic")
    p.add_argument("--force", action="store_true",
                   help="重收已有交付，或收集尚未结束项目的当前快照")
    p.set_defaults(fn=cmd_delivery)

    p = sub.add_parser("deliveries", help="外部回执箱：列出/补发/投递/确认")
    p.add_argument("--state", default="",
                   choices=["", "queued", "delivered", "acked", "dead"])
    p.add_argument("--reply-to", default="", help="按外部回执地址过滤")
    p.add_argument("--topic", default="", help="按 topic 过滤")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--dispatch", action="store_true", help="投递所有到期回执")
    p.add_argument("--dead", action="store_true", help="只列死信（dead）回执")
    p.add_argument("--redrive", default="", help="把某条 dead 回执重放回队列")
    p.add_argument("--finalize", default="", help="强制为某 topic 收口并入箱")
    p.add_argument("--ack", default="", help="确认某条回执 id")
    p.add_argument("--by", default="", help="确认人")
    p.set_defaults(fn=cmd_deliveries)

    p = sub.add_parser("handoff", help="读交接包")
    p.add_argument("task_id")
    p.add_argument("--seq", type=int, default=0)
    p.set_defaults(fn=cmd_handoff)

    p = sub.add_parser("outbox", help="审查外部动作的本地审批包；批准不等于执行")
    p.add_argument("--topic", default="")
    p.add_argument("--item", default="")
    p.add_argument("--decision", choices=["approve", "reject"])
    p.set_defaults(fn=cmd_outbox)

    p = sub.add_parser("strategy", help="战略提案：列出/生成/立项/忽略")
    p.add_argument("--propose", action="store_true", help="立即生成一批提案")
    p.add_argument("--accept", default="", help="提案 id：立项")
    p.add_argument("--dismiss", default="", help="提案 id：忽略")
    p.set_defaults(fn=cmd_strategy)

    p = sub.add_parser("phases", help="打印阶段机")
    p.set_defaults(fn=cmd_phases)

    p = sub.add_parser("tree", help="单元树只读视图（容器/workstream/终局）")
    p.add_argument("--topic", required=True)
    p.set_defaults(fn=cmd_tree)

    p = sub.add_parser("cancel-subtree", help="取消目标子树：只写根黑板持久队列，"
                       "由推进器消费（不发信号不删 worktree）")
    p.add_argument("--unit", required=True, help="目标全局 unit_id")
    p.add_argument("--reason", default="", help="为什么取消（进队列审计）")
    p.add_argument("--by", default="", help="谁取消的（进队列审计）")
    p.set_defaults(fn=cmd_cancel_subtree)

    # 人话动词（产品面）：新用户只记 setup/submit/cockpit/watch/
    # pause/resume/steer/result；上面的内部命令保留给脚本与调试。
    p = sub.add_parser("setup", help="首次上手快速体检：能不能开始、先敲哪一条")
    p.add_argument("--init", action="store_true",
                   help="最小配置向导：建数据目录、生成 agents.json（不覆盖、不碰密钥）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_setup)

    p = sub.add_parser("cockpit", help="任务驾驶舱：现在干什么/卡在哪/花多少/还差什么/需要你什么")
    p.add_argument("topic", nargs="?", default="")
    p.add_argument("--all", action="store_true", help="含已完成任务")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_cockpit)

    p = sub.add_parser("watch", help="盯着一个任务推进，终态/需你决定时退出")
    p.add_argument("topic")
    p.add_argument("--interval", type=float, default=5.0)
    p.add_argument("--polls", type=int, default=0,
                   help="最多轮询次数（0=不限；测试/脚本用）")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_watch)

    p = sub.add_parser("pause", help="暂停整个任务（只报任务名；--instruction 带新要求重规划）")
    p.add_argument("topic")
    p.add_argument("--instruction", default="",
                   help="新目标/新约束：恢复时按此重规划")
    p.add_argument("--by", default="")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_pause)

    p = sub.add_parser("resume", help="恢复暂停的任务（内部参数系统自解）")
    p.add_argument("topic")
    p.add_argument("--steer", default="",
                   help="重规划恢复时补充的要求")
    p.add_argument("--by", default="")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_resume)

    p = sub.add_parser("steer", help="中途补一句要求（不回退阶段；改目标用 pause --instruction）")
    p.add_argument("topic")
    p.add_argument("message")
    p.add_argument("--by", default="")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_steer)

    p = sub.add_parser("ask", help="发起结构化决策请求（问题/选项后果/默认结果）")
    p.add_argument("topic")
    p.add_argument("--question", required=True)
    p.add_argument("--option", action="append", default=[],
                   help='"选项:后果"，可重复')
    p.add_argument("--default", required=True,
                   help="不决定时系统保持什么状态")
    p.add_argument("--deadline", default="")
    p.add_argument("--by", default="")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_ask)

    p = sub.add_parser("amend", help="修订任务书：改目标/加硬约束，版本化落账并暂停重规划")
    p.add_argument("topic")
    p.add_argument("--goal", default="", help="新目标（与 --constraint 二选一）")
    p.add_argument("--constraint", default="", help="新硬约束")
    p.add_argument("--reason", default="")
    p.add_argument("--by", default="")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_amend)

    p = sub.add_parser("accept", help="验收交付：记录接受收据")
    p.add_argument("topic")
    p.add_argument("--note", default="")
    p.add_argument("--by", default="")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_accept)

    p = sub.add_parser("reject", help="打回交付：说明原因，立链接原交付的返工任务")
    p.add_argument("topic")
    p.add_argument("--reason", required=True,
                   help="哪里不满意、要改成什么样")
    p.add_argument("--by", default="")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_reject)

    args = ap.parse_args(argv)
    # OTel 可选导出：trace/metrics/logs 任一 endpoint 显式配置时注册
    # 关闭 hook（各面独立显式开，默认零变化）。
    if os.environ.get("AGENT_STACK_OTEL_ENDPOINT", "").strip() \
            or os.environ.get(
                "AGENT_STACK_OTEL_METRICS_ENDPOINT", "").strip() \
            or os.environ.get(
                "AGENT_STACK_OTEL_LOGS_ENDPOINT", "").strip() \
            or os.environ.get(
                "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "").strip() \
            or os.environ.get(
                "OTEL_EXPORTER_OTLP_ENDPOINT", "").strip():
        try:
            from agent_stack.apps import otel_pipeline as _OTEL
            _OTEL.register_export_hook()
        except Exception as exc:  # noqa: BLE001（观测接线失败不挡主流程）
            print(f"! OTel 导出 hook 注册失败：{exc}", file=sys.stderr)
    # 持续改进/RSI：一版成功收口后自动派下一版（未配置标签的项目 no-op）。
    try:
        from agent_stack.flow import delivery_dispatch as _DD
        from agent_stack.flow import improvement as _IMP
        _DD.register_topic_closed_hook(_IMP.on_topic_finalized)
    except Exception as exc:  # noqa: BLE001（持续改进接线失败不挡主流程）
        print(f"! 持续改进 hook 注册失败：{exc}", file=sys.stderr)
    try:
        return args.fn(args)
    except BrokenPipeError:  # noqa: swallow（下游管道关闭丢弃剩余输出，退出码 1 告知调用方）
        return 1
    except Exception as exc:  # noqa: BLE001  # 顶层用户面边界
        # 未预期异常不裸抛 traceback：收敛成 UserError 三段
        # （发生了什么/原因/下一步）；完整堆栈只在调试开关下打印。
        if os.environ.get("AGENT_STACK_DEBUG", "").strip() in ("1", "true"):
            traceback.print_exc()
        from agent_stack.apps.user_error import from_exception
        return _fail(from_exception(
            exc, what="操作没完成（未预期错误）",
            next_cmd="python3 scripts/flow.py cockpit"
                     "（先看任务状态）；复现时加 AGENT_STACK_DEBUG=1"
                     " 看完整堆栈"), args)


def cmd_tree(args, store=None) -> int:
    """单元树只读视图（B4-r2）：容器链逐层状态 + 每容器 workstream 概要。
    零写入：不建目录、不持锁、不改任何账本。"""
    from agent_stack.store.topic import TopicStore
    store = store or TopicStore()
    name = args.topic
    if not store.exists(name):
        print(f"topic 不存在：{name}")
        return 2

    root_topic = store.load(name)
    if root_topic.engine_version == "quad_step_v1":
        from agent_stack.flow.engine_router import tree_view
        def walk_quad(node, indent=""):
            bits = [str(node.get("unit_id") or ""), str(node.get("goal") or ""),
                    f"phase={node.get('phase')}",
                    f"schedule={node.get('schedule_state')}",
                    f"control={node.get('control_state')}", f"epoch={node.get('epoch')}"]
            if node.get("blocked_by"):
                bits.append("blocked_by=" + ",".join(node["blocked_by"]))
            checks = node.get("checks") or {}
            bits.append("checks=" + ",".join(sorted(checks)))
            print(indent + "  ".join(bits))
            for child in node.get("children") or []:
                walk_quad(child, indent + "  ")
        walk_quad(tree_view(name, store=store))
        return 0

    def walk(nm: str, indent: str) -> None:
        t = store.load(nm)
        bits = [f"{nm}", f"phase={t.phase}"]
        if str(getattr(t, "control_state", "") or "") != "":
            bits.append(f"ctl={t.control_state}")
        if str(getattr(t, "terminal_outcome", "") or ""):
            bits.append(f"outcome={t.terminal_outcome}")
        bits.append(f"depth={getattr(t, 'depth', 0) or 0}")
        roster = getattr(t, "roster", None) or []
        if roster:
            bits.append(f"roster={len(roster)}")
        if str(getattr(t, "budget_state", "") or "") not in ("", "ok"):
            bits.append(f"budget={t.budget_state}")
        print(indent + "  ".join(bits))
        for ws in store.load_workstreams(nm):
            ws_bits = [ws.id, f"state={ws.state}", f"agent={ws.agent}"]
            if ws.rework_round:
                ws_bits.append(f"rework={ws.rework_round}")
            print(indent + "  · ws " + "  ".join(ws_bits))
        for c in (t.children or []):
            c = str(c)
            if store.exists(c):
                walk(c, indent + "  ")
            else:
                print(indent + f"  ⚠ 子容器账本缺失：{c}")

    walk(name, "")
    return 0


def cmd_cancel_subtree(args, store=None) -> int:
    """取消目标子树（B4-r2/R12+R13）：定位目标所属根容器 → 只向根黑板
    追加 pending 请求。不发信号、不删 worktree、不获取编排锁；verdict
    与执行全部由单推进器（unit_runner.step 顶部）完成。"""
    from agent_stack.flow import cancel_queue as CQ
    from agent_stack.store.topic import TopicStore
    store = store or TopicStore()
    owner = CQ.resolve_target(store, args.unit)
    if owner is None:
        print(f"目标 unit_id 找不到：{args.unit}（不落请求——无处路由）")
        return 2
    root = CQ.resolve_root(store, owner)
    bb_root = store.dir(root) / "blackboard"
    out = CQ.submit(bb_root, args.unit, reason=args.reason, by=args.by)
    tag = "去重（已有同目标 pending）" if out["deduped"] else "已入队"
    print(f"{tag}：request_id={out['request_id']} 根={root} "
          f"队列={bb_root / CQ.QUEUE}")
    print("推进器下一 tick 消费：先落 verdict 再停止子树"
          "（paused_by=flow:manual，不自动醒）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
