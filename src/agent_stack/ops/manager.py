"""manager —— 系统级管理者的**纯逻辑**：影响面判定、提示词、裁决解析。

为什么需要它
------------
原来"管理者"只有 `scheduler.py`：它决定优先级、并发、抢占，是**确定性策略**。
这没错，但它回答不了"这次改动会不会影响别的 topic / 共享接口 / 服务启动路径"。
实测 2026-11-02：一个只在单文件上通过的改动，可能改到任务线共享模块的共享
接口，而流水线里没有任何一处会抬头看整个系统。

这个模块只做三件事（不碰 IO，方便单测）：
  1. `triggers()`       —— 哪些改动**结构上**需要全局判断（不是关键词匹配）；
  2. `build_prompt()`   —— 把全局快照 + 改动 + 触发原因拼成审查任务；
  3. `parse_verdict()`  —— 只接受 approve/rework/block，解析失败一律 fail-closed。

真正的 IO（采集快照、起会话、写记录）在 `scripts/manager.py`。
依赖方向：life → scripts/manager.py → ops/manager.py；
反过来不成立，避免又长成一张网。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

# 与"全局"直接相关的路径。判据是**结构**（谁在启动路径、谁被多处 import），
# 不是"标题里有没有全局两个字"——关键词门禁误判率高，而且很容易被绕。
SHARED_PREFIXES = (
    "bin/",
    "config/",
    "hooks/",
    "roles/",
    "systemd/",
    "src/agent_stack/",
    "install.sh",
    "pyproject.toml",
)
SHARED_SCRIPTS = {
    "agent-bridge.py", "conductor.py", "health.py", "life.py", "liveness.py",
    "manager.py", "priv.py", "recover.py", "sandbox.py",
    "scheduler.py", "supervisor.py", "sync-profile.py", "topic.py",
}
# 这些目录只影响单个交付物，不触发全局审查。
LOCAL_PREFIXES = ("docs/", "tests/", "dashboard/", "skills/")


def norm_path(p: str) -> str:
    """统一成仓库相对路径：去掉 ./、~/agent-stack/、绝对前缀。"""
    s = str(p or "").strip().replace("\\", "/")
    s = re.sub(r"^~?/?agent-stack/", "", s)
    s = re.sub(r"^\./", "", s)
    # 保留裸 Path.home()：归一化对象是报告里出现的真实宿主绝对路径
    # （<真家>/agent-stack/...），与 AGENT_STACK_HOME 隔离家无关；
    # 用 paths.home() 在隔离下剥不掉真家前缀、归一化失效。
    home = str(Path.home()).replace("\\", "/")
    if s.startswith(home + "/agent-stack/"):
        s = s[len(home) + len("/agent-stack/"):]
    return s.lstrip("/")


def shared_hits(paths: list[str]) -> list[str]:
    out: list[str] = []
    for raw in paths:
        p = norm_path(raw)
        if not p or p.startswith(LOCAL_PREFIXES):
            continue
        if p.startswith(SHARED_PREFIXES) or (
                p.startswith("scripts/") and Path(p).name in SHARED_SCRIPTS):
            out.append(p)
    return sorted(set(out))


def _paths_from_plan(tasks: list[dict]) -> list[str]:
    out: list[str] = []
    for t in tasks or []:
        out += [str(x) for x in (t.get("write_set") or [])]
    return out


def _paths_from_payload(scope: str, payload: dict) -> list[str]:
    if scope == "plan":
        return _paths_from_plan(payload.get("tasks") or [])
    if scope == "task":
        return [str(x) for x in (payload.get("write_set") or [])] + \
               [str(x) for x in (payload.get("changed") or [])]
    if scope == "proposal":
        # 真实提案是 [{"artifact":..., "dest":...}]；也接受直接写路径字符串，
        # 免得调用方格式差一点就把审核流程打成 AttributeError（那不是 fail-closed，
        # 是崩溃，会掩盖真正的判断）。
        out: list[str] = []
        for t in payload.get("targets") or []:
            out.append(str(t.get("dest") or "") if isinstance(t, dict)
                       else str(t or ""))
        return out
    return []


def _inflight(snap: dict, topic: str) -> list[dict]:
    out: list[dict] = []
    for t in snap.get("topics") or []:
        if str(t.get("name") or "") == str(topic):
            continue
        for task in t.get("in_flight") or []:
            out.append({"topic": t.get("name"), **task})
    return out


def cross_topic_conflicts(scope: str, payload: dict, snap: dict,
                          topic: str) -> list[dict]:
    """本次要写的文件，是否被**别的 topic 在飞的任务**同时占着。

    这不是"可能冲突"，是同一份工作区/文件被两条线同时改。合并时必冲突，
    更糟的是后合并的一方会覆盖前一方已经验证过的内容。
    """
    mine = {norm_path(p) for p in _paths_from_payload(scope, payload) if p}
    if not mine:
        return []
    out: list[dict] = []
    for task in _inflight(snap, topic):
        theirs = {norm_path(p) for p in (task.get("write_set") or [])}
        hit = sorted(mine & theirs)
        if hit:
            out.append({"topic": task.get("topic"), "task": task.get("id"),
                        "state": task.get("state"), "files": hit})
    return out


def same_plan_conflicts(tasks: list[dict]) -> list[dict]:
    """同一份计划里两个任务写同一个文件。并行执行必互相覆盖。"""
    seen: dict[str, str] = {}
    out: list[dict] = []
    for t in tasks or []:
        for raw in t.get("write_set") or []:
            p = norm_path(raw)
            if not p:
                continue
            if p in seen and seen[p] != str(t.get("id")):
                out.append({"file": p, "tasks": [seen[p], str(t.get("id"))]})
            else:
                seen[p] = str(t.get("id"))
    return out


def triggers(scope: str, payload: dict, snap: dict, topic: str = "") -> list[str]:
    """返回触发原因；空列表 = 结构上没有全局影响，可直接放行。

    每条都能指到一个具体对象（文件/任务/服务），不是"看起来重要"。
    """
    why: list[str] = []
    paths = _paths_from_payload(scope, payload)
    hits = shared_hits(paths)
    if hits:
        why.append("改动落在共享路径：" + "、".join(hits[:6]))

    if scope == "plan":
        dup = same_plan_conflicts(payload.get("tasks") or [])
        if dup:
            why.append("计划内写集冲突：" + "；".join(
                f"{d['file']}（{'+'.join(d['tasks'])}）" for d in dup[:3]))
    conflicts = cross_topic_conflicts(scope, payload, snap, topic)
    if conflicts:
        why.append("与其他 topic 在飞任务写同一文件：" + "；".join(
            f"{c['topic']}/{c['task']}→{'、'.join(c['files'][:3])}"
            for c in conflicts[:3]))

    if scope == "proposal" and str(payload.get("kind") or "") == "system":
        why.append("系统动作（kind=system）：会改变服务/资源/权限状态")
    if scope == "proposal" and str(payload.get("risk") or "") == "guarded":
        why.append("提案自评 guarded（改动需要检查点/回滚）")

    # 目标里点名了多个产物且跨目录：往往是"顺手重构"，影响面不止一个文件。
    if scope == "plan":
        _tasks = payload.get("tasks") or []
        _dirs = {str(Path(norm_path(p)).parent) for p in _paths_from_plan(_tasks)}
        if len(_tasks) >= 4 and len(_dirs) >= 3:
            why.append(f"计划跨 {len(_dirs)} 个目录、{len(_tasks)} 个任务，"
                       f"需要判断整体一致性")
    return why


def _short(obj, limit: int = 12000) -> str:
    try:
        s = json.dumps(obj, ensure_ascii=False, indent=1, default=str)
    except Exception:  # noqa: BLE001
        s = str(obj)
    return s if len(s) <= limit else s[:limit] + "\n…（已截断）"


def build_prompt(scope: str, payload: dict, snap: dict,
                 reasons: list[str], *, diff: str = "",
                 topic: str = "") -> str:
    """审查任务的完整提示词。**材料都在这里**，不要求模型自己去找。"""
    label = {"plan": "计划", "task": "任务改动", "proposal": "自主改动提案"}[scope]
    return (
        f"## 你的身份\n"
        f"你是这台设备上多智能体系统的**管理者**，不是执行者。"
        f"现在要审的是：{topic or '（无 topic）'} 的一个{label}。\n\n"
        f"## 为什么找你（确定性触发，不是关键词）\n"
        + "\n".join(f"- {x}" for x in reasons) +
        "\n\n## 全局快照（控制面刚采集，字段都可核对）\n"
        f"```json\n{_short(snap, 14000)}\n```\n\n"
        f"## 待审内容\n```json\n{_short(payload, 10000)}\n```\n"
        + (f"\n## 实际改动（worktree diff）\n```diff\n{diff[:8000]}\n```\n"
           if diff else "") +
        "\n## 你必须回答的四件事\n"
        "1. **整体影响**：会不会改变别的 topic、共享接口、服务启动路径、"
        "资源预算或冻结区语义？指到具体文件/字段，不要写'可能有影响'。\n"
        "2. **并发放大**：这个改动与快照里其他在飞任务/会话会不会互相覆盖、"
        "重复劳动或争同一份额度？\n"
        "3. **验证是否配得上风险**：现有验证命令能否证明这次改动的关键行为？"
        "有没有'测了不相关的东西'或'恒真命令'？\n"
        "4. **回滚与下一步**：如果上线后失败，怎么退；下一步最该先做哪一件事。\n\n"
        "## 裁决（只输出 JSON，第一个字符必须是 {）\n"
        "{\n"
        '  "verdict": "approve|rework|block",\n'
        '  "impact": ["具体影响，带文件/字段"],\n'
        '  "cross_topic": ["与其他 topic/任务的冲突，没有就空数组"],\n'
        '  "verification_gap": ["验证覆盖不到的关键行为，没有就空数组"],\n'
        '  "required_changes": ["verdict=rework 时必须给出可执行修改项"],\n'
        '  "risks": ["仍有残余风险，没有就空数组"],\n'
        '  "evidence": [{"file": "路径", "line": 0, "what": "你核对到的事实"}],\n'
        '  "next_step": "一句话",\n'
        '  "reasons": ["为什么这样判"]\n'
        "}\n\n"
        "口径：\n"
        "- **approve**：没有未缓解的全局风险，可以继续；有建议写进 risks，"
        "但不要用'最好再…'拖住能上线的改动。\n"
        "- **rework**：必须改完再继续；required_changes 要能直接执行。\n"
        "- **block**：需要人决策，或改动会破坏系统自保/恢复路径。\n"
        "- 证据不足就判 block/rework，不要猜。**你只能读，不能改任何文件。**\n"
    )


VERDICTS = {"approve", "rework", "block"}


def parse_verdict(text: str) -> dict:
    """从模型输出里取裁决。取不到 → block（fail-closed）。

    **不接受"默认通过"**：管理者没给出判断时，放行一个全局改动比拦下来贵得多。
    """
    obj: dict = {}
    try:
        from agent_stack.core.jsonx import extract_json
        got = extract_json(text or "")
        if isinstance(got, dict):
            obj = got
    except Exception:  # noqa: BLE001  # noqa: swallow（巡检回复JSON提取失败先记空对象，随后还有花括号块兜底解析）
        obj = {}
    if not obj:
        # 模型常在 JSON 前后带说明；退一步找最后一个花括号块。
        m = re.findall(r"\{.*\}", text or "", re.S)
        if m:
            try:
                got = json.loads(m[-1])
                if isinstance(got, dict):
                    obj = got
            except Exception:  # noqa: BLE001  # noqa: swallow（花括号块也解析不了记空对象，最终判block并标parse_error）
                obj = {}
    if not obj:
        return {"verdict": "block", "parse_error": True,
                "reasons": ["管理者没有返回可解析的 JSON（fail-closed）"]}
    v = str(obj.get("verdict") or "").strip().lower()
    if v not in VERDICTS:
        obj["verdict"] = "block"
        obj.setdefault("reasons", []).append(
            f"裁决值非法（{v or '空'}），按 block 处理")
        obj["parse_error"] = True
        return obj
    obj["verdict"] = v
    for key in ("impact", "cross_topic", "verification_gap",
                "required_changes", "risks", "evidence", "reasons"):
        val = obj.get(key)
        if val is None:
            obj[key] = []
        elif not isinstance(val, list):
            obj[key] = [str(val)]
    return obj


def record_path(root: Path, scope: str, ident: str) -> Path:
    """决策落盘位置。按 scope 分目录，文件名带时间戳，不覆盖历史。"""
    from datetime import datetime
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", str(ident or "unknown"))[:80]
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    return Path(root) / "manager" / f"{scope}-{safe}-{ts}.json"


def write_record(root: Path, scope: str, ident: str, record: dict) -> str:
    p = record_path(root, scope, ident)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(record, ensure_ascii=False, indent=1),
                     encoding="utf-8")
        return str(p)
    except OSError:
        return ""
