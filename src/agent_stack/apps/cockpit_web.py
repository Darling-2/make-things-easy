"""驾驶舱 Web 动作层（agent-dashboard 的 HTTP 面收口到这里）。

dashboard 脚本只做传输与鉴权；动作语义全部走既有受控机制
（intake / quad_intervention / intervention / human_actions /
acceptance），页面不发明第二条控制路径；未知动作明确拒绝。
who 固定服务端 "web"，不信请求体自报身份（审计身份不可冒充，
与 console 动作同纪律）。
"""

from __future__ import annotations


def _cockpit_action_submit(store, payload: dict) -> dict:
    """与 console _action_submit 同源：同一 intake、origin 固定 human，
    channel 标明来自驾驶舱。"""
    from agent_stack.flow import intake
    goal = str(payload.get("goal") or "").strip()
    if not goal:
        return {"ok": False, "why": "目标为空：先写一句要系统"
                                   "做什么"}
    r = intake.submit(goal, origin="human",
                      submitted_by="web",
                      channel="cockpit", store=store)
    return {"ok": True, "topic": r.topic.name,
            "phase": r.topic.phase,
            "priority": r.priority, "preempted": r.preempted}


def _cockpit_action_pause(store, payload: dict) -> dict:
    from agent_stack.apps import cockpit as CK
    return CK.pause_task(
        store, str(payload.get("task") or ""), who="web",
        instruction=str(payload.get("instruction") or ""))


def _cockpit_action_resume(store, payload: dict) -> dict:
    from agent_stack.apps import cockpit as CK
    return CK.resume_task(store, str(payload.get("task") or ""), who="web")


def _cockpit_action_steer(store, payload: dict) -> dict:
    from agent_stack.apps import cockpit as CK
    return CK.steer_task(
        store, str(payload.get("task") or ""),
        str(payload.get("message") or ""),
        who="web")


def _cockpit_action_accept(store, payload: dict) -> dict:
    from agent_stack.apps import acceptance as AC
    return AC.accept(store, str(payload.get("task") or ""), who="web",
                     note=str(payload.get("note") or ""))


def _cockpit_action_reject(store, payload: dict) -> dict:
    from agent_stack.apps import acceptance as AC
    return AC.reject(store, str(payload.get("task") or ""), who="web",
                     reason=str(payload.get("reason") or ""))


def _cockpit_action_nh_do(store, payload: dict) -> dict:
    """待人工行操作：resolve/allow/deny/gate_option/snooze/retry。"""
    from agent_stack.apps import cockpit as CK
    from agent_stack.flow import human_actions as HA
    op = str(payload.get("op") or "")
    iid = str(payload.get("id") or "")
    note = str(payload.get("note") or "")
    if op == "resolve":
        # choice=结构化业务选项 id，落 resolved.choice
        # 供消费端读（如个人提案 approve→立项）。
        return HA.resolve(
            iid, note=note, who="web",
            choice=str(payload.get("choice") or ""))
    if op in ("allow", "deny"):
        # gate 镜像行真裁决：option 直达 decision_gate，
        # 只打收据不放行是此前 Web 面死路。
        return HA.resolve(iid, note=note, option=op, who="web")
    if op == "gate_option":
        # gate 自定义裁决选项（provided 等）：option id
        # 由 human_actions 校验（pending gate + 选项集），
        # 非法明确拒绝，不打假收据。
        return HA.resolve(
            iid, note=note, who="web",
            option=str(payload.get("option") or ""))
    if op == "snooze":
        return HA.snooze(iid, CK.SNOOZE_DURATION, who="web")
    if op == "retry":
        return HA.retry(iid, who="web")
    return {"ok": False, "why": f"未知待人工动作：{op!r}"}


def _cockpit_action_nh_recover(store, payload: dict) -> dict:
    from agent_stack.flow import human_actions as HA
    return HA.recover(str(payload.get("id") or ""), who="web")


#: 驾驶舱动作 → 处理器（统一签名 (store, payload) -> dict）。
_COCKPIT_ACTION_HANDLERS = {
    "submit": _cockpit_action_submit,
    "pause": _cockpit_action_pause,
    "resume": _cockpit_action_resume,
    "steer": _cockpit_action_steer,
    "accept": _cockpit_action_accept,
    "reject": _cockpit_action_reject,
    "nh_do": _cockpit_action_nh_do,
    "nh_recover": _cockpit_action_nh_recover,
}


def _cockpit_action(payload: dict) -> dict:
    """驾驶舱动作白名单：submit/pause/resume/steer/accept/reject/
    nh_do/nh_recover；未知动作明确拒绝。"""
    try:
        from agent_stack.store.topic import TopicStore
        act = str(payload.get("action") or "")
        handler = _COCKPIT_ACTION_HANDLERS.get(act)
        if handler is None:
            return {"ok": False, "why": f"未知驾驶舱动作：{act!r}"}
        return handler(TopicStore(), payload)
    except Exception as exc:  # noqa: BLE001  # 用户面边界，why 给人看
        from agent_stack.apps.user_error import UserError
        if isinstance(exc, UserError):
            return {"ok": False, "why": f"{exc.what}；下一步：{exc.next_cmd}"}
        return {"ok": False, "why": f"{type(exc).__name__}: {exc}"}
