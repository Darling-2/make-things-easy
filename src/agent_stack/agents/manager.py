"""管理者 —— 管流程、管设备、管架构，**不直接改系统**。

用户的要求：
「管理者agent，管理这套agent流程，确保流程没有问题。并检查设备状态，文件，
架构等等。也可以去提出topic给2.的自主探索agent去优化」

与 supervisor 的分工（这条边界必须硬）
------------------------------------
| | supervisor（进程） | manager（agent） |
|---|---|---|
| 对象 | 进程 | 流程与架构 |
| 判据 | 进程活着、心跳、磁盘 | 阶段停滞、工作流空转、架构漂移 |
| 动作 | 重启、拉起 | 提议、要求重规划、记事件 |
| 工具 | 全部 | 只读（file/web/search） |

管理者**不重启进程**（那是 supervisor 的事），**不改代码**（那是执行者的事），
**不直接建 topic**（那会绕过检查）。

为什么"不直接建 topic"这条要写死
------------------------------
如果管理者能直接建 topic，它就成了一条不受审查的写入路径：
它觉得该改什么就建一个 topic，跳过"探索者查证据 → 检查者判值不值得"。
那正是用户设计的入口要防的事。所以管理者只能**提议**：
写一个 `Finding`，交给探索者调研、检查者评估，然后才立项。

这与"管理"的字面含义有张力，但这是刻意的：管理者的价值是**看见**
（流程卡在哪、架构偏离到哪），不是**下命令**。
"""

from __future__ import annotations

import json
from datetime import datetime

from agent_stack.contracts import Finding
from agent_stack.agents.base import Agent, AgentTask
from agent_stack.core import token_budget as _TB

FLOW_SCHEMA = """只输出 JSON：
{
  "verdict": "healthy|degraded|blocked",
  "observations": ["看到了什么（每条带证据：文件:行号 / 命令输出 / 时间戳）"],
  "problems": [
    {"where": "哪个阶段/哪个文件", "what": "什么问题", "impact": "会怎样变坏",
     "fix": "建议怎么处理"}
  ],
  "proposals": [
    {"problem": "要解决什么", "evidence": ["证据"], "proposal": "建议做什么",
     "expected_benefit": "会好多少", "risks": ["可能弄坏什么"],
     "alternatives": ["考虑过的替代方案及为何不选"],
     "touched_paths": ["预计改动的文件路径"],
     "effort": "small|medium|large",
     "new_dimensions": ["本轮新发现的维度（没有可空）"]}
  ]
}"""


GOVERNANCE_SCHEMA = """只输出 JSON（不要多余文字）：
{
  "action": "inject_directive|prune_and_replan|force_split|force_merge|arbitrate_contract|keep_failed|escalate_human",
  "reason": "一句话理由（带证据）",
  "instruction": "注入给规划/执行者的具体约束或重拆指令",
  "target_units": ["需要局部剪枝的 Unit ID"],
  "split": {"parts": 3, "note": "强行改粒度要求"},
  "merge_units": ["需要合并/退役的 Unit ID"],
  "parent_id": "契约僵局时的父 Unit ID",
  "cr_id": "ContractCR ID（arbitrate_contract 时）",
  "approve": true
}"""

_GOVERNANCE_ACTIONS = frozenset({
    "inject_directive", "prune_and_replan", "force_split", "force_merge",
    "arbitrate_contract", "keep_failed", "escalate_human",
})


def _load_governance_obj(raw):
    """把 dict 或内嵌 JSON 文本解析成对象；失败返回 `(None, 错误信息)`。"""
    if isinstance(raw, dict):
        return raw, ""
    from agent_stack.core.jsonx import find_json_object
    body = find_json_object(str(raw or ""))
    if not body:
        return None, "没有 JSON"
    try:
        return json.loads(body), ""
    except ValueError as exc:
        return None, str(exc)


def _nonempty_str_list(values, limit: int) -> list[str]:
    """保留原始字符串（不 strip 输出），仅过滤空白项并截断到 limit 条。"""
    return [str(x) for x in (values or []) if str(x or "").strip()][:limit]


def _normalize_governance_fields(obj: dict, action: str) -> dict:
    """把治理决策的自由字段归一化到固定形状与长度上限。"""
    out = dict(obj)
    out["action"] = action
    out["reason"] = str(obj.get("reason") or obj.get("why") or "").strip()[:1000]
    out["instruction"] = str(
        obj.get("instruction") or obj.get("prompt") or "").strip()[:2000]
    out["target_units"] = _nonempty_str_list(obj.get("target_units"), 12)
    out["merge_units"] = _nonempty_str_list(obj.get("merge_units"), 12)
    out["parent_id"] = str(obj.get("parent_id") or "").strip()
    out["cr_id"] = str(obj.get("cr_id") or "").strip()
    out["approve"] = bool(obj.get("approve", True))
    return out


def parse_governance_decision(raw) -> dict:
    """解析 Topic Manager 治理决策；非法形状返回 `{"action": ""}`。"""
    obj, parse_error = _load_governance_obj(raw)
    if parse_error:
        return {"action": "", "reason": "", "parse_error": parse_error}
    if not isinstance(obj, dict):
        return {"action": "", "reason": "", "parse_error": "不是对象"}
    action = str(obj.get("action") or "").strip().lower()
    if action not in _GOVERNANCE_ACTIONS:
        return {"action": "", "reason": str(obj.get("reason") or ""),
                "parse_error": f"非法 action：{action!r}"}
    return _normalize_governance_fields(obj, action)


def parse_flow_report(raw: str) -> dict:
    """解析管理者报告。解析不了返回 `{"verdict": "unknown"}`——
    **不返回 healthy**：解析失败说明不了系统健康。"""
    from agent_stack.core.jsonx import find_json_object
    body = find_json_object(raw)
    if not body:
        return {"verdict": "unknown", "problems": [], "proposals": [],
                "observations": [], "parse_error": "没有 JSON"}
    try:
        obj = json.loads(body)
    except ValueError as exc:
        return {"verdict": "unknown", "problems": [], "proposals": [],
                "observations": [], "parse_error": str(exc)}
    if not isinstance(obj, dict):
        return {"verdict": "unknown", "problems": [], "proposals": [],
                "observations": [], "parse_error": "不是对象"}
    v = str(obj.get("verdict") or "").strip().lower()
    if v not in ("healthy", "degraded", "blocked"):
        v = "unknown"
    return {
        "verdict": v,
        "observations": [str(x) for x in (obj.get("observations") or [])][:20],
        "problems": [x for x in (obj.get("problems") or []) if isinstance(x, dict)][:10],
        "proposals": [x for x in (obj.get("proposals") or []) if isinstance(x, dict)][:3],
    }


def _finding_id(index: int) -> str:
    """生成带秒级时间戳与序号的 Finding id（与原内联格式一致）。"""
    return f"m-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{index}"


def _finding_created_at() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _proposal_finding(p: dict, index: int, author: str, problem: str) -> Finding:
    """把一条 proposal 原文构造成 Finding；problem 已由调用方去空白/去重。"""
    ev = p.get("evidence")
    return Finding(
        id=_finding_id(index),
        source="manager",
        problem=problem[:1200],
        evidence=[str(x) for x in ev][:8] if isinstance(ev, list) else [],
        proposal=str(p.get("proposal") or "").strip()[:1200],
        expected_benefit=str(p.get("expected_benefit") or "").strip()[:600],
        risks=[str(x) for x in (p.get("risks") or [])][:6],
        alternatives=[str(x) for x in (p.get("alternatives") or [])][:6],
        effort=(str(p.get("effort") or "medium").strip().lower()
                if str(p.get("effort") or "").strip().lower()
                in ("small", "medium", "large") else "medium"),
        touched_paths=[str(x) for x in (p.get("touched_paths") or [])][:16],
        new_dimensions=[str(x) for x in (p.get("new_dimensions") or [])][:6],
        created_at=_finding_created_at(),
        author=author,
    )


def _problem_finding(p: dict, index: int, author: str,
                     where: str, what: str, fix: str, problem: str) -> Finding:
    """把一条带位置/修法的 problem 构造成 Finding。"""
    return Finding(
        id=_finding_id(index),
        source="manager",
        problem=problem,
        evidence=[f"{where}：{what}"[:800]],
        proposal=fix[:1200],
        expected_benefit=str(p.get("impact") or "").strip()[:600],
        risks=[str(x) for x in (p.get("risks") or [])][:6],
        alternatives=[str(x) for x in (p.get("alternatives") or [])][:6],
        effort=(str(p.get("effort") or "medium").strip().lower()
                if str(p.get("effort") or "").strip().lower()
                in ("small", "medium", "large") else "medium"),
        touched_paths=([str(x) for x in (p.get("touched_paths") or [])][:16]
                       or ([where.split(":")[0]] if where else [])),
        created_at=_finding_created_at(),
        author=author,
    )


def _findings_from_proposals(report: dict, author: str,
                             out: list[Finding], seen: set[str]) -> bool:
    """从 proposals 提取 Finding；达到 3 条返回 True 让主流程提前结束。"""
    for p in (report.get("proposals") or [])[:3]:
        problem = str(p.get("problem") or "").strip()
        if not problem or problem in seen:
            continue
        seen.add(problem)
        out.append(_proposal_finding(p, len(out), author, problem))
        if len(out) >= 3:
            return True
    return False


def _findings_from_problems(report: dict, author: str,
                            out: list[Finding], seen: set[str]) -> None:
    """从 problems 中提取有位置+修法的缺陷；最多补足到 3 条。"""
    for p in (report.get("problems") or [])[:6]:
        where = str(p.get("where") or "").strip()
        what = str(p.get("what") or "").strip()
        fix = str(p.get("fix") or "").strip()
        if not (where and what and fix):
            continue
        problem = f"{where}：{what}"[:1200]
        if problem in seen:
            continue
        seen.add(problem)
        out.append(_problem_finding(p, len(out), author, where, what, fix, problem))
        if len(out) >= 3:
            break


def to_findings(report: dict, *, author: str = "manager") -> list[Finding]:
    """把管理者报告里的**提议与可执行问题**转成 `Finding`，交给探索者去查。

    只转 `proposals` 是不够的：快速体检里模型经常把"哪里坏了、怎么修"写进
    `problems`（带 where/what/fix），而 `proposals` 只留一条总提议。那些
    具体问题于是只留在报告里，不会进入"探索 → 检查 → 立项"的改进回路。
    这里把两类都转，总数仍封顶 3 条——一次体检提太多等于没有优先级。

    转的时候**保留原证据**但不标记为已验证：`author="manager"` 让下游知道
    这是"提议"不是"调研结论"。探索者的工作是去核实它。
    """
    out: list[Finding] = []
    seen: set[str] = set()
    if _findings_from_proposals(report, author, out, seen):
        return out

    # `problems` 里的具体缺陷（有位置 + 修法）同样值得进入改进回路。
    _findings_from_problems(report, author, out, seen)
    return out


def _audit_timeout() -> int:
    """一次体检的时间预算。面板 `timeout_budget.audit_s`，出厂 900 秒。"""
    try:
        from agent_stack import limits as L
        v = int(L.get("timeout_budget.audit_s", 900) or 900)
        return max(120, min(7200, v))
    except Exception:  # noqa: BLE001  # noqa: swallow（体检超时面板读不到时退回出厂900秒，不让巡检失去时间预算）
        return 900


class Manager(Agent):
    role = "manager"

    def prompt_body(self, task: AgentTask) -> str:
        # 系统提示词就是 `roles/manager.md`（v4 体检岗位，由 `Agent.prompt()`
        # 读取），这里不再重复。曾经 MANAGER_SYS 是代码常量、md 是 v2 复核
        # 岗位的旧文，两者会在同一次会话里首尾相接（实测 2026-11-04 17:05 /
        # 23:10）——2026-11-04 深查后归一：md 即 v4 提示词，v2 复核岗位在
        # `scripts/manager.py` 里留冻结副本。
        parts = [
            f"# 你要检查的范围\n{task.goal}",
        ]
        if task.material:
            parts.append(f"# 当前系统状态（由控制面采集，不是模型自述）\n{task.material}")
        parts.append(
            "# 材料边界\n上面的状态已经覆盖服务、设备、topic 账本与最近事件。"
            "不要通读仓库：最多再核对 2 个证据点（文件/网页），然后就必须"
            "输出 JSON。你的价值是判断，不是把摘要重新查一遍。")
        if task.read_set:
            parts.append("# 可以读的东西\n" +
                         "\n".join(f"  - {x}" for x in task.read_set))
        if task.feedback:
            parts.append(f"# 上一轮没通过\n{task.feedback}")
        parts.append(f"# 输出\n{FLOW_SCHEMA}")
        return "\n\n".join(parts)

    def _fast_report(self, material: str, *, llm=None, log=None) -> tuple[dict, str, str]:
        """一次无工具补全做体检。返回 `(报告, 原文, 模型)`；失败返回空报告。

        为什么先走这条路：管理者的输入是控制面已经采集好的摘要（服务、异常
        topic、最近事件、模块规模），它要的是**判断**，不是再去仓库里漫游。
        2026-11-12 实弹体检实测：带只读工具的会话两次都撞满 900s（一次 525s
        后 rc=2，一次 374s 被杀），而同一份摘要用无工具补全几十秒就能给出
        JSON。工具路径保留为兜底：快速路径解析失败时再起会话核对。
        """
        fn = getattr(llm, "complete_json", None) if llm is not None else None
        if fn is None:
            try:
                from agent_stack.gateways import model as _MODEL
                fn = _MODEL.complete_json
            except Exception:  # noqa: BLE001  # noqa: swallow（网关不可用=快速路径不可用，走工具兜底）
                return {}, "", ""
        prompt = (f"{self.prompt()}\n\n---\n\n"
                  f"# 当前系统状态（由控制面采集，不是模型自述）\n{material}\n\n"
                  "# 材料边界\n只依据上面的状态判断；需要核对但材料没给的，"
                  "写进 observations 并标『未核对』，不要编造。\n\n"
                  f"# 输出\n{FLOW_SCHEMA}")
        try:
            d = fn(prompt, kind="ops", agent="manager",
                   max_tokens=_TB.MANAGER_TOKENS, timeout=180) or {}
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（快速路径失败=退回工具会话）
            (log or (lambda m: None))(
                f"  ! 管理者快速体检失败，退回工具会话：{type(exc).__name__}: {exc}")
            return {}, "", ""
        rep = parse_flow_report(json.dumps(d, ensure_ascii=False)
                                if isinstance(d, dict) else str(d))
        model = str(d.get("auditor_model") or d.get("model") or "fast") \
            if isinstance(d, dict) else ""
        return rep, json.dumps(d, ensure_ascii=False)[:4000], model

    def review_flow(self, *, material: str, cwd=None, store=None,
                    tracker=None, llm=None, log=None) -> dict:
        """跑一次流程体检。返回解析后的报告（可能 `verdict=unknown`）。

        **先快速路径，再工具兜底。** 快速路径是一次无工具补全：摘要里已经
        有服务/异常 topic/事件，足够判断；工具会话只在快速路径答不出 JSON
        时启动，用于核对"这个函数到底存不存在"这类事实。两条路都保留，
        是因为"判断"与"取证"是两件事，不该每次都付 15 分钟的会话钱。
        """
        log = log or (lambda m: None)
        rep, fast_raw, fast_model = self._fast_report(material, llm=llm, log=log)
        if rep.get("verdict") != "unknown":
            log(f"  · 管理者快速体检：verdict={rep.get('verdict')}，"
                f"问题 {len(rep.get('problems') or [])} 条")
            rep["_raw"] = fast_raw
            rep["_model"] = fast_model
            self._save_last(rep, fast_raw, fast_model)
            return rep

        # 无 agent 预检：快速路径已失败且本机没有任何可用后端
        # （无 Hermes/CLI、无 http/api/mailbox 配置）时，工具会话
        # 只会两次撞满超时。明确降级返回 unknown，确定性内部
        # 指标提案照常产出——自主线不该在无 agent 的设备上假死。
        try:
            from agent_stack.agents.shell import backend_status
            backend = backend_status("manager")
        except Exception:  # noqa: BLE001  # noqa: swallow（预检本身失败不挡原路径）
            backend = {"ok": True}
        if not backend.get("ok"):
            log(f"  ! 管理者无可用 agent 后端，确定性降级："
                f"{backend.get('why')}（{backend.get('hint')}）")
            rep = {"verdict": "unknown", "problems": [], "proposals": [],
                   "observations": [f"无可用 agent：{backend.get('why')}"],
                   "parse_error": "no-agent-backend", "degraded": True,
                   "_raw": fast_raw, "_model": fast_model}
            self._save_last(rep, fast_raw, fast_model)
            return rep

        fb = ""
        rep = {"verdict": "unknown", "problems": [], "proposals": [],
               "observations": []}
        res = None
        for attempt in (1, 2):
            res = self.act(AgentTask(
                goal="检查流程健康、设备状态与架构一致性",
                cwd=cwd or ".", material=material, feedback=fb,
                timeout=_audit_timeout(), time_budget=_audit_timeout(),
                difficulty="light",
                read_set=["config/frozen.json", "config/limits.json",
                          "src/agent_stack/", "roles/"]),
                store=store, tracker=tracker, llm=llm, log=log)
            rep = parse_flow_report(res.out)
            if rep.get("verdict") != "unknown":
                break
            log(f"  ! 管理者报告解析失败（第 {attempt} 次）："
                f"{rep.get('parse_error', '?')}")
            fb = ("你上一次的输出无法解析成 JSON。只输出一个 JSON 对象："
                  "第一个字符必须是 `{`，不要解释、不要 markdown 围栏、"
                  "不要在 JSON 前后写任何话。字段见上面的 schema。")
        rep["_raw"] = (res.out if res else fast_raw)[:4000]
        rep["_model"] = (res.model if res else fast_model)
        self._save_last(rep, rep["_raw"], rep["_model"])
        return rep

    def propose_governance(self, material: str, *, llm=None, log=None) -> dict:
        """树外 Topic Manager 治理裁决：无解/预算熔断才交人，否则自动纠偏。"""
        log = log or (lambda m: None)
        fn = getattr(llm, "complete_json", None) if llm is not None else None
        if fn is None:
            try:
                from agent_stack.gateways import model as _MODEL
                fn = _MODEL.complete_json
            except Exception as exc:  # noqa: BLE001  # noqa: swallow（网关不可用=治理裁决失败，保留升级）
                raise RuntimeError(f"治理模型不可用：{type(exc).__name__}: {exc}") from exc
        prompt = (f"{self.prompt()}\n\n---\n\n"
                  "# 你正在作为树外 Topic Manager 裁决 Quad 升级/僵局\n"
                  f"# 账本材料（由控制面采集，不是模型自述）\n{material}\n\n"
                  "# 规则\n"
                  "优先用自动治理动作恢复推进：注入约束、局部剪枝重拆、强行改粒度、"
                  "接口僵局拍板。只有当确实无解或材料显示预算熔断时才选 "
                  "keep_failed / escalate_human。不要编造材料里没有的事实。\n\n"
                  f"# 输出\n{GOVERNANCE_SCHEMA}")
        try:
            d = fn(prompt, kind="ops", agent="manager",
                   max_tokens=_TB.MANAGER_TOKENS, timeout=180) or {}
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（上游失败=保留升级待下一班）
            raise RuntimeError(f"治理模型调用失败：{type(exc).__name__}: {exc}") from exc
        decision = parse_governance_decision(
            d if isinstance(d, dict) else str(d))
        if not decision.get("action"):
            log(f"  ! 治理决策解析失败：{decision.get('parse_error', '?')}")
            raise RuntimeError(f"治理决策无效：{decision.get('parse_error', '')}")
        return decision

    @staticmethod
    def _save_last(rep: dict, raw: str, model: str) -> None:
        try:
            from agent_stack.runtime.paths import life_dir
            p = life_dir() / "manager-last.md"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"# 管理者最近一次原始输出\n\n模型：{model}\n"
                         f"verdict：{rep.get('verdict')}\n\n---\n\n{raw}",
                         encoding="utf-8")
        except OSError:  # noqa: swallow（manager-last.md 是给人看的落盘副本，写失败不影响本轮结论）
            pass


__all__ = ["Manager", "parse_flow_report", "parse_governance_decision",
           "to_findings", "FLOW_SCHEMA", "GOVERNANCE_SCHEMA"]
