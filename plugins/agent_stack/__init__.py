"""agent_stack 插件 — 把 agent-stack 的能力暴露成 Hermes 原生工具

为什么做成插件
--------------
之前 agent 要用这套系统，只能靠 `terminal` 去敲 `agent-stack tell ...`，
前提是它得先知道有这个命令、还记得语法。换个入口（企业微信、Telegram、
子 agent）就没有这个上下文了。

注册成原生工具后，**任何 Hermes 会话**都能直接调用：
    agent_tell     给另一个 agent 发只读问答/信息
    agent_room     群里说话（@名字 只触发无工具问答）
    agent_read     读群聊记录
    agent_inbox    看某个 agent 的收件箱
    agent_status   全栈状态（服务 / 网关栈 / 资源）

所以从 CLI、企业微信、Telegram、子 agent 进来的请求，能力完全一致。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

# 仓库根从**本文件位置**推导：装到 ~/.hermes/plugins/ 下时 parents[2] 是
# ~/.hermes，不是仓库——那才是回落到 ~/agent-stack 的时机（运行时读的
# 本来就应该是部署副本的 docs）。写死 home 的老问题是：在仓库/worktree
# 里跑测试，读的也是部署副本，绿灯绿的是别处的文件。
STACK = Path(os.environ.get("AGENT_STACK_ROOT")
             or Path(__file__).resolve().parents[2]).expanduser()
if not (STACK / "src" / "agent_stack").is_dir():
    STACK = (Path(os.environ.get("AGENT_STACK_HOME") or Path.home()).expanduser()
             / "agent-stack")
SCRIPTS = STACK / "scripts"

# ── 防循环嵌套 ────────────────────────────────────────────────
# 本质问题：agent 调 agent_tell → 起一个 hermes 子进程 → 子进程也有 agent_tell
# → 可以再调 → 无限递归。每次递归都是一个完整 Hermes 进程（峰值 200-700MB），
# 4G 内存几分钟就 OOM。
#
# 三道闸门，各挡一种失败模式：
#   1. 深度闸：超过 MAX_DEPTH 拒绝。**判据是进程树，不是环境变量**——
#      agent 可以 `AGENT_STACK_DEPTH=0` 伪装成第 0 层，但伪造不了 /proc 里的
#      ppid 链。详见 scripts/delegation.py。
#   2. 自调用闸：不允许 agent 给自己发消息（最常见的死循环起点）
#   3. 并发闸：同时运行的 hermes 子进程数超限时拒绝
#
# 数字不在这里写：面板的 turns.recursion_max_depth / turns.session_max_children
# 才是来源（旧版这三处各写各的：本层 3/2、tell.py 3/6、消息桥 3——
# 面板拖到 8 也管不到 agent 派同伴这条路）。并发还会再和"当前内存还敢开
# 几个"取小值，拒绝理由里会说是哪一条绑住的。

sys.path.insert(0, str(SCRIPTS))
try:
    from delegation import (current_depth as _current_depth,
                            delegate_guard as _delegate_guard,
                            max_depth as _max_depth)
except Exception:  # noqa: BLE001  # noqa: swallow（delegation 缺失时闸门退化为"只判自调用"，不能反过来把协作全锁死）
    def _current_depth(_pid=None):  # 兜底：退回环境变量
        try:
            return int(os.environ.get("AGENT_STACK_DEPTH", "0")), "env"
        except (TypeError, ValueError):
            return 0, "env"

    def _delegate_guard(target, sender, depth=None, count=None):
        return (f"拒绝：不能给自己（{sender}）发消息，会形成自循环。"
                if target == sender and target != "*" else None)

    def _max_depth():
        return 3


def _depth() -> int:
    """当前嵌套深度。由进程树判定（delegation.current_depth），环境变量只兜底。"""
    return _current_depth()[0]


def _running_children() -> int:
    """当前正在跑的 hermes 一次性进程数（含自己）。"""
    try:
        r = subprocess.run(
            ["ps", "-eo", "args="],
            capture_output=True, text=True, timeout=5,
        )
        n = 0
        for line in (r.stdout or "").splitlines():
            if "hermes" in line and " -z " in line:
                n += 1
        return n
    except Exception:  # noqa: BLE001  # noqa: swallow（插件层hermes进程数数不出来返回0，并发计数本轮不拦）
        return 0


def _guard(target: str, sender: str) -> str | None:
    """问答不申请 Hermes/RSS 并发，只保留深度和自调用闸。"""
    if target == sender and target != "*":
        return "拒绝：不能给自己发消息"
    if _depth() >= _max_depth():
        return "拒绝：消息嵌套已达上限，请直接返回信息"
    return None


def _run(args: list[str], timeout: int = 60, extra_env: dict[str, str] | None = None) -> str:
    """跑一个脚本，返回 stdout（失败时返回可读的错误）。"""
    env = {**os.environ, **(extra_env or {})}
    try:
        r = subprocess.run(
            ["python3", *args],
            capture_output=True, text=True, timeout=timeout,
            cwd=str(STACK), env=env,
        )
        out = (r.stdout or "").strip()
        err = (r.stderr or "").strip()
        if r.returncode == 0:
            return out or "（无输出）"
        return f"失败（rc={r.returncode}）\n{err or out}"[:1500]
    except subprocess.TimeoutExpired:
        return f"超时（{timeout}s）"
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"


def _self() -> str:
    """运行时身份；未标识的模型工具调用不冒充 human。"""
    return os.environ.get("AGENT_STACK_SELF") or "external-hermes"


# ── 工具实现 ──────────────────────────────────────────────────
def agent_tell(args: dict[str, Any], **_: Any) -> str:
    agent = str(args.get("agent") or "").strip()
    message = str(args.get("message") or "").strip()
    if not agent or not message:
        return "需要 agent 和 message 两个参数"

    kind = str(args.get("type") or "request")
    if kind not in ("request", "response", "status_report", "alert") or any(
            k in args for k in ("verify", "verify_commands")):
        return "agent_tell 仅只读问答/信息；创建工作或验收请用 stack_submit"
    me = _self()  # 不接受模型传 sender=human 来冒充人类来源
    refusal = _guard(agent, me)
    if refusal:
        return refusal

    stamped = f"[[hops:{_depth() + 1}]] {message}"
    cmd = [str(SCRIPTS / "tell.py"), "send", agent, stamped,
           "--type", kind, "--sender", me]
    if args.get("priority"):
        cmd += ["--priority", str(args["priority"])]
    return _run(cmd)


def agent_room(args: dict[str, Any], **_: Any) -> str:
    text = str(args.get("message") or "").strip()
    if not text:
        return "需要 message 参数"

    me = _self()
    cap_d = _max_depth()
    if _depth() >= cap_d:
        return (
            f"拒绝：嵌套已达上限 {cap_d} 层。\n"
            f"群聊会触发被 @ 的 agent，同样有递归风险。请直接把结果返回调用方。"
        )

    stamped = f"[[hops:{_depth() + 1}]] {text}"
    cmd = [str(SCRIPTS / "room.py"), "say", stamped, "--sender", me]
    return _run(cmd)


def agent_read(args: dict[str, Any], **_: Any) -> str:
    n = int(args.get("limit") or 20)
    return _run([str(SCRIPTS / "room.py"), "read", str(n)])


def agent_inbox(args: dict[str, Any], **_: Any) -> str:
    agent = str(args.get("agent") or "human").strip()
    return _run([str(SCRIPTS / "tell.py"), "inbox", agent])


def _busy_agents_line(busy: list[dict]) -> str:
    """顶部「正在工作 N 个」摘要；没有忙的 agent 时不带名单。"""
    if not busy:
        return "正在工作 0 个 agent"
    names = "、".join(
        f"{a['name']}（{(a.get('current') or '')[:40]}）" for a in busy)
    return f"正在工作 {len(busy)} 个 agent：{names}"


def _agent_state_line(a: dict) -> str:
    """单个 agent 的状态行：执行中优先，其次待处理，否则空闲。"""
    if a.get("running"):
        st = "执行中"
    elif a.get("pending"):
        st = f"待处理 {a['pending']}"
    else:
        st = "空闲"
    return f"  {a['name']}: {st}"


def _gateways_line(gws: list[dict]) -> str | None:
    """网关在线状态汇总；无网关时返回 None（不输出该行）。"""
    if not gws:
        return None
    return "网关 " + " · ".join(
        f"{g['name']}{'✓' if g.get('up') else '✗'}" for g in gws)


def agent_status(args: dict[str, Any], **_: Any) -> str:
    """复用看板快照，返回结构化摘要（比 status 命令更适合模型读）。"""
    try:
        r = subprocess.run(
            ["python3", str(SCRIPTS / "agent-dashboard.py"), "--once"],
            capture_output=True, text=True, timeout=30,
        )
        d = json.loads(r.stdout)
    except Exception as exc:  # noqa: BLE001
        return f"取不到状态: {type(exc).__name__}: {exc}"

    agents = d.get("agents", [])
    busy = [a for a in agents if a.get("running")]
    lines = [_busy_agents_line(busy)]
    lines.extend(_agent_state_line(a) for a in agents)

    c = (d.get("tasks") or {}).get("counts") or {}
    lines.append(f"任务 完成 {c.get('completed', 0)} · 排队 {c.get('queued', 0)} · 失败 {c.get('failed', 0)}")
    gw_line = _gateways_line(d.get("gateways") or [])
    if gw_line is not None:
        lines.append(gw_line)
    r2 = d.get("resources") or {}
    lines.append(f"内存 {r2.get('mem_avail_mb')}/{r2.get('mem_total_mb')}MB · {r2.get('temp_c')}°C")
    s = d.get("rsi") or {}
    lines.append(f"RSI {s.get('counter')}/{s.get('threshold')}")
    return "\n".join(lines)


def agent_list(args: dict[str, Any], **_: Any) -> str:
    return _run([str(SCRIPTS / "tell.py"), "agents"])


# ── 可用性检查 ────────────────────────────────────────────────
def _available() -> bool:
    """只有装了 agent-stack 才暴露这些工具，否则不占上下文。"""
    return (SCRIPTS / "tell.py").exists() and (SCRIPTS / "room.py").exists()


def _str(desc: str) -> dict[str, Any]:
    return {"type": "string", "description": desc}


# ── v3：外部接入（只读为主 + 一个受控的提交入口）────────────────
# 为什么单独一组工具而不是让 agent 去敲 `agent-stack flow`：
# 外部会话（Telegram / 企业微信 / 子 agent）里没有"这个仓库有什么命令"
# 的上下文。注册成原生工具，任何会话都能直接问系统状态。
#
# 边界：前四个只读，最后一个写。写入口单独一个名字，模型不会"顺手"调用它。
def _ext():
    """延迟导入 gateways/external。导入失败返回 None，工具退化为提示语。"""
    try:
        sys.path.insert(0, str(STACK / "src"))
        from agent_stack.gateways import external as E
        return E
    except Exception:  # noqa: BLE001  # noqa: swallow（没装 v3 时不该让插件崩）
        return None


def stack_status(**_: Any) -> str:
    E = _ext()
    if E is None:
        return "v3 流程未安装（缺 agent_stack.gateways.external）"
    return E.as_json(E.status())


def stack_topics(phase: str = "", limit: int = 30, **_: Any) -> str:
    E = _ext()
    if E is None:
        return "v3 流程未安装"
    return E.as_json(E.topics(phase=phase or "", limit=int(limit or 30)))


def stack_workstreams(name: str, **_: Any) -> str:
    E = _ext()
    if E is None:
        return "v3 流程未安装"
    return E.as_json(E.workstreams(str(name or "")))


def stack_handoff(task_id: str, seq: int = 0, **_: Any) -> str:
    E = _ext()
    if E is None:
        return "v3 流程未安装"
    r = E.handoff(str(task_id or ""), seq=int(seq or 0))
    return (r.get("markdown") if r.get("ok")
            else str(r.get("error") or "没有交接包"))


def stack_submit(goal: str, note: str = "", request_id: str = "",
                 reply_to: str = "", **_: Any) -> str:
    """提交一个目标到系统。**唯一会改变系统状态的工具。**

    打的是 `origin=external`：比人低一档、比自主高一档。它不会抢占
    人正在做的事，但会排在自主探索前面。

    `request_id` / `reply_to` 是回执关联：Topic 关闭后，系统把交付摘要
    和产物清单写进 delivery-outbox，外部用 `stack_deliveries(reply_to)`
    取回，再用 `stack_delivery_ack(id)` 确认。
    """
    E = _ext()
    if E is None:
        return "v3 流程未安装"
    sys.path.insert(0, str(STACK / "src"))
    from agent_stack.flow import delivery_dispatch as DD
    r = DD.submit_external(
        str(goal or ""), submitted_by="external-hermes",
        note=str(note or ""), request_id=str(request_id or ""),
        reply_to=str(reply_to or ""))
    return E.as_json(r.to_dict())


def stack_tree(name: str, **_: Any) -> str:
    """一个 Topic 的真实执行拓扑（Quad Unit 树或旧账工作流）。"""
    E = _ext()
    if E is None:
        return "v3 流程未安装"
    return E.as_json(E.tree(str(name or "")))


def stack_deliveries(reply_to: str = "", state: str = "",
                     limit: int = 50, **_: Any) -> str:
    """取回外部提交的终态回执；按 reply_to 过滤。"""
    E = _ext()
    if E is None:
        return "v3 流程未安装"
    return E.as_json(E.deliveries(reply_to=str(reply_to or ""),
                                  state=str(state or ""),
                                  limit=int(limit or 50)))


def stack_delivery_ack(item: str, **_: Any) -> str:
    """确认已收到回执（幂等；只有 delivered 状态可确认）。"""
    E = _ext()
    if E is None:
        return "v3 流程未安装"
    return E.as_json(E.delivery_ack(str(item or ""),
                                    by="external-hermes"))


def stack_guide(**_: Any) -> str:
    """返回《外部 Hermes 接入指南》全文（docs/EXTERNAL-HERMES-GUIDE.md）。

    文档是**唯一事实源**，这里只是运行时读它——doc 改了工具就变，
    不会出现"工具说的是一套、文档写的是另一套"。找不到文件时给出
    最小的可用提示（六个工具名 + 一条禁手），而不是空串：
    一个一无所知的外部会话比一个拿到降级指南的会话更糟。
    """
    try:
        return (STACK / "docs" / "EXTERNAL-HERMES-GUIDE.md").read_text(
            encoding="utf-8")
    except OSError:  # noqa: swallow（指南文件缺失：降级为最小提示，不抛给会话）
        return (
            "# 外部 Hermes 接入（降级指南：完整版在 ~/agent-stack/docs/EXTERNAL-HERMES-GUIDE.md）\n"
            "工具：stack_status（先调这个）/ stack_topics / stack_tree /"
            " stack_workstreams / stack_handoff / stack_deliveries /"
            " stack_delivery_ack / stack_submit（唯一改状态，仅用户要求时）/ stack_guide。\n"
            "提交目标要写清可验收的产物与命令；提交时带 reply_to，关闭后用"
            " stack_deliveries 取回执；failed 的 topic 不要重提同目标绕过；"
            "不要直接改 ~/topics 与 ~/life 下的文件。")


# ── 注册 ──────────────────────────────────────────────────────
_TOOLS: dict[str, tuple[Any, str, dict[str, Any], list[str]]] = {
    "agent_tell": (
        agent_tell,
        "给另一个 agent 发只读问答/信息，无工具、无命令或文件执行能力。"
        "问答通过薄模型补全，回复写回收件箱。"
        "需要改动、创建工作或验收必须使用 stack_submit，不要用 tell 派任务。",
        {
            "agent": _str("目标 agent 名，如 worker / researcher。用 agent_list 看有哪些"),
            "message": _str("只读问题或信息；有改动需求请用 stack_submit"),
            "type": {"type": "string",
                     "enum": ["request", "response", "status_report", "alert"],
                     "description": "默认 request（只触发无工具问答）；response 不触发"},
            "priority": {"type": "string",
                         "enum": ["critical", "high", "normal", "low"],
                         "description": "优先级，默认 normal"},
        },
        ["agent", "message"],
    ),
    "agent_room": (
        agent_room,
        "在多智能体群聊里发言，所有人都能看到。"
        "不带 @ 只广播；带 @名字 只触发无工具问答，回复会贴回群里。"
        "创建工作或要求改动必须用 stack_submit。",
        {
            "message": _str("要说的信息。用 @worker 指定问答对象，不派发工作"),
        },
        ["message"],
    ),
    "agent_read": (
        agent_read,
        "读群聊记录，看大家最近在聊什么、agent 回了什么。",
        {"limit": {"type": "integer", "description": "读最近多少条，默认 20"}},
        [],
    ),
    "agent_inbox": (
        agent_inbox,
        "看某个 agent 的收件箱，包括未读消息和已回的答复。",
        {"agent": _str("agent 名，默认 human")},
        [],
    ),
    "agent_status": (
        agent_status,
        "查看多智能体系统当前状态：哪些 agent 正在工作、在做什么、"
        "任务完成情况、网关健康、资源占用、RSI 进度。",
        {},
        [],
    ),
    "agent_list": (
        agent_list,
        "列出所有已知 agent，以及各自有多少条消息。",
        {},
        [],
    ),
    # ── v3 流程 ────────────────────────────────────────────
    "stack_status": (
        stack_status,
        "【v3 流程】系统总览：各阶段的 topic 数量、在飞的工作流、"
        "消息队列积压、设备健康（内存/磁盘/温度/负载，以及 systemd 报 failed 的"
        "单元）、还有**你自己还剩多少提交额度**（external 那块）。"
        "问「系统现在在干什么」「有没有卡住」「还能不能再提任务」时先调这个。",
        {},
        [],
    ),
    "stack_topics": (
        stack_topics,
        "【v3 流程】列出 topic 与各自阶段、来源（人/外部/管理者/自主）、"
        "优先级、工作流完成数。想知道「有哪些活」时用它。",
        {
            "phase": _str("只列某个阶段（received/planning/running/…），空=全部"),
            "limit": {"type": "integer", "description": "最多几条，默认 30"},
        },
        [],
    ),
    "stack_workstreams": (
        stack_workstreams,
        "【v3 流程】看某个 topic 拆成了哪几个部分、每个部分由哪个角色负责、"
        "跑到第几轮、上一轮的缺陷是什么。",
        {"name": _str("topic 名（用 stack_topics 查）")},
        ["name"],
    ),
    "stack_handoff": (
        stack_handoff,
        "【v3 流程】读某个工作流的交接包：上一任 agent 做到哪、"
        "哪些路试过不行、下一步该干什么。会话被交接时用它接手。",
        {
            "task_id": _str("任务 id，形如 <topic>-<workstream>"),
            "seq": {"type": "integer", "description": "第几次交接，0=最新"},
        },
        ["task_id"],
    ),
    "stack_submit": (
        stack_submit,
        "【v3 流程】把一个目标提交进系统。会打上 external 标签并排队，"
        "比人提交低一档、比自主探索高一档。"
        "这是本组工具里唯一会改变系统状态的——只在用户明确要求时调用。"
        "带 reply_to 提交后，Topic 关闭时可用 stack_deliveries 取回执。",
        {
            "goal": _str("要做什么，写清楚可验收的目标"),
            "note": _str("备注：为什么提这个、有什么背景"),
            "request_id": _str("调用方幂等键（可选）；重复提交同一个 request_id 会落回同一回执"),
            "reply_to": _str("回执地址（可选），如 telegram:chat、wecom:user、external-hermes:session"),
        },
        ["goal"],
    ),
    "stack_tree": (
        stack_tree,
        "【v3 流程】看一个 Topic 的真实执行拓扑：Quad Topic 返回 Unit 树"
        "（目标/相位/依赖/检查/失败原因），旧账返回工作流列表。",
        {"name": _str("topic 名（用 stack_topics 查）")},
        ["name"],
    ),
    "stack_deliveries": (
        stack_deliveries,
        "【v3 流程】取回外部提交的终态回执：交付摘要、产物清单与哈希、"
        "验证结论、回执状态。按 reply_to 过滤；拿到后调 stack_delivery_ack。",
        {
            "reply_to": _str("提交时给的 reply_to；空=全部"),
            "state": _str("queued/delivered/acked/dead；空=全部"),
            "limit": {"type": "integer", "description": "最多几条，默认 50"},
        },
        [],
    ),
    "stack_delivery_ack": (
        stack_delivery_ack,
        "【v3 流程】确认已收到某条回执（只有 delivered 状态可确认，幂等）。",
        {"item": _str("回执 id（stack_deliveries 返回的 16 位 id）")},
        ["item"],
    ),
    "stack_guide": (
        stack_guide,
        "【v3 流程】返回《外部 Hermes 接入指南》：这套系统是什么、优先级、"
        "本组工具的用法、怎么提交一个好目标、边界与礼仪。"
        "第一次接入、或忘了怎么用时调它。",
        {},
        [],
    ),
}


def register(ctx) -> None:
    for name, (handler, desc, props, required) in _TOOLS.items():
        params: dict[str, Any] = {"type": "object", "properties": props}
        if required:
            params["required"] = required
        ctx.register_tool(
            name=name,
            toolset="agent_stack",
            handler=handler,
            description=desc,
            schema={"name": name, "description": desc, "parameters": params},
            emoji="🕸",
            check_fn=_available,
        )
