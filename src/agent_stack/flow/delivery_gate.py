"""真实世界交付闸门。

为什么单独一个模块
------------------
终审是一个模型。模型可以看漏、可以被一段写得漂亮的报告说服，也可以在
"重试到通过"的过程中把上一轮确认的阻塞缺陷忘掉。2026-11-07 的两个参考
topic 就是这样过的：m2 的 RELEASE_NOTES 指向 `github.com/example/repo`，
m3 的媒体联系记录根本没有文件，终审仍然放行。

这里的检查全是确定性的，不花 token，也不相信报告里的自述：
  · 机器需求：在合并后的工作区里真的执行验收命令；
  · 占位符：扫描交付文件里的 example.com / {owner} / 通用社区首页；
  · 项目身份：README/演示必须描述本仓库，不能把上游 Hermes 的成果算成本项目；
  · 外部联系：必须有已批准的 outbox 和可核 evidence 文件；
  · 研究基线：开放型目标必须有真实来源和同类产品；
  · 视频/演示：必须有原始录制或媒体证据，不能只有一个合成 GIF。

它不替代检查者；它只负责把"客观可判的假成功"在终审之前拦下来。
"""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path

from agent_stack.ports import exec as PEXEC

_PLACEHOLDER_RE = re.compile(
    r"\bexample\.(com|org|net)\b|"
    r"github\.com/(user|example|your[-_]?name)/|"
    r"\{[A-Za-z_][A-Za-z0-9_]*\}|"
    r"\b(?:TODO|FIXME|PLACEHOLDER)\b(?!\.\w)",
    re.I)
_BARE_CHAT_HOME_RE = re.compile(
    r"https?://(?:www\.)?(?:discord\.com|slack\.com)/?(?:[\"'\s]|$)", re.I)
_UNRESOLVED_RE = re.compile(
    r"\bP0\b.*(未解决|未完成|blocked|缺失|待补|必填|placeholder|example\.com|"
    r"不通过|failed|未生成|尚未)|"
    r"(未解决|未完成|blocked|缺失|待补|placeholder|example\.com|未生成|尚未)"
    r".*\bP0\b|"
    r"\bDRAFT\b|待评审|待确认",
    re.I)
_TEXT_SUFFIX = {".md", ".txt", ".json", ".yaml", ".yml", ".sh", ".py",
                ".toml", ".csv", ".html", ".js", ".ts"}
_MEDIA_RE = re.compile(r"视频|GIF|演示|60\s*秒|录屏", re.I)


def _text(path: Path) -> str:
    try:
        if path.suffix.lower() not in _TEXT_SUFFIX and path.name != "README":
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _route_to(path: str, workstreams: list) -> str:
    rel = str(path or "").replace("\\", "/")
    for w in workstreams:
        for x in (getattr(w, "write_set", None) or []):
            if rel == str(x) or rel.startswith(str(x).rstrip("/") + "/"):
                return str(getattr(w, "id", "") or "")
    return ""


def _problem(where: str, what: str, fix: str, *, severity: str = "blocker",
             category: str = "correctness", route_to: str = "") -> dict:
    return {"where": where, "what": what, "fix": fix,
            "severity": severity, "category": category,
            "route_to": route_to, "repro": {}}


def _run(cmd: str, workspace: Path, timeout: int = 120, *,
         read_only_paths: tuple[Path, ...] = ()) -> tuple[int | None, str]:
    from agent_stack.runtime import sandbox
    from agent_stack.core import sandbox_policy as SPOLICY

    reason = sandbox.refuse_reason(cmd)
    if reason:
        return None, reason
    enabled, required, policy_reason = SPOLICY.decision()
    try:
        if required:
            sandbox.require_quad_sandbox()
        if enabled:
            argv, _ = sandbox.wrap(cmd, workspace, read_only_paths=read_only_paths)
            result = PEXEC.run(argv, cwd=str(workspace), timeout=timeout)
        else:
            result = PEXEC.run(cmd, cwd=str(workspace), timeout=timeout, shell=True)
    except sandbox.SandboxUnavailable as exc:
        return None, str(exc)
    return result.returncode, result.all


def _approved_outbox(topic_dir: Path, workstream: str, action: dict) -> dict:
    from agent_stack.contracts import serde as SERDE
    from agent_stack.store.outbox import OUTBOX_RECORD, action_digest
    want = action_digest(action)
    for p in sorted((topic_dir / "outbox").glob("*.json")):
        try:
            row = SERDE.check_record(
                OUTBOX_RECORD,
                json.loads(p.read_text(encoding="utf-8")), where=str(p))
        except (OSError, ValueError):  # noqa: swallow（审批包读不到/坏 JSON/坏信封：跳过这一份不放行，不影响其余包）
            continue
        if str(row.get("workstream") or "") != workstream:
            continue
        if str(row.get("state") or "") != "approved":
            continue
        if str(row.get("action_sha256") or "") != want:
            continue
        return row
    return {}


def _check_outreach(topic_dir: Path, workspace: Path, ws, problems: list,
                    requirements: dict[str, dict]) -> bool:
    from agent_stack.flow.workstream import outreach_action
    before = len(problems)
    ids = {str(x) for x in (getattr(ws, "requirement_ids", None) or [])}
    if not ids or not ids.issubset(requirements):
        problems.append(_problem(
            f"{ws.id} / requirement_ids",
            "外部联系未绑定原始 external_contact 需求，或绑定了未知需求",
            "用 requirement_ids 精确绑定本次交付的原始外联需求",
            route_to=ws.id))
        return False
    try:
        action = outreach_action(ws)
        counts = [int(requirements[rid].get("min_evidence") or 0) for rid in ids]
        counts.append(action["min_records"])
        if any(n < 1 for n in counts):
            raise ValueError("记录下限必须 >= 1")
        need = max(counts)
    except (TypeError, ValueError, OverflowError):
        problems.append(_problem(
            f"{ws.id} / outreach",
            "原始 min_evidence 或工作流 min_records 无效",
            "提供正整数证据下限；不得降低原始需求", route_to=ws.id))
        return False
    item = _approved_outbox(topic_dir, ws.id, action)
    if not item:
        problems.append(_problem(
            f"{ws.id} / outbox",
            "外部联系没有用户批准记录，不能把本地文档当成已联系",
            "先走 `agent-stack flow outbox` 申请审批，批准后再执行并写证据",
            route_to=ws.id))
        return False
    evidence = workspace / "outreach" / "evidence.jsonl"
    if not evidence.is_file():
        problems.append(_problem(
            f"{ws.id} / outreach/evidence.jsonl",
            "外部联系缺少 evidence.jsonl（收件人/时间/状态/证据）",
            "每条联系追加一行记录，并附 message_id 或 reply_evidence",
            route_to=ws.id))
        return False
    rows = []
    try:
        for line in evidence.read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError("每条记录必须是 JSON 对象")
                rows.append(row)
    except (OSError, ValueError) as exc:
        problems.append(_problem(
            f"{ws.id} / outreach/evidence.jsonl",
            f"证据文件无法解析：{type(exc).__name__}: {exc}",
            "写成一行一个 JSON 对象", route_to=ws.id))
        return False
    if len(rows) < need:
        problems.append(_problem(
            f"{ws.id} / outreach/evidence.jsonl",
            f"只有 {len(rows)} 条联系记录，少于要求的 {need} 条",
            f"补齐到至少 {need} 条可核记录", route_to=ws.id))
    allowed = {
        str(x.get("address") or x.get("name") or "").strip()
        for x in ((item.get("action") or {}).get("recipients") or [])
        if isinstance(x, dict)
    }
    allowed.discard("")
    for i, row in enumerate(rows, 1):
        if not all(row.get(k) for k in ("recipient", "sent_at", "status",
                                        "approval_id")):
            problems.append(_problem(
                f"{ws.id} / outreach/evidence.jsonl:{i}",
                "联系记录缺 recipient/sent_at/status/approval_id",
                "补齐字段；未回复写 pending", route_to=ws.id))
            continue
        if str(row.get("approval_id")) != str(item.get("id")):
            problems.append(_problem(
                f"{ws.id} / outreach/evidence.jsonl:{i}",
                "联系记录的 approval_id 与已批准包不一致",
                "使用本次批准的 id，或重新申请审批", route_to=ws.id))
        if allowed and str(row.get("recipient")) not in allowed:
            problems.append(_problem(
                f"{ws.id} / outreach/evidence.jsonl:{i}",
                "联系对象不在用户批准的收件人名单里",
                "只联系审批名单中的人；新增对象需重新申请审批",
                route_to=ws.id))
        if str(row.get("status")) == "replied" and not row.get("reply_evidence"):
            problems.append(_problem(
                f"{ws.id} / outreach/evidence.jsonl:{i}",
                "状态写了 replied，但没有 reply_evidence",
                "附回复截图/邮件原文路径；没有回复就写 pending",
                route_to=ws.id))
        if _PLACEHOLDER_RE.search(str(row.get("recipient") or "")):
            problems.append(_problem(
                f"{ws.id} / outreach/evidence.jsonl:{i}",
                "收件人是占位/示例地址",
                "换成真实收件人", route_to=ws.id))
    return len(problems) == before


def _check_sources(workspace: Path, root: str, problems: list) -> None:
    path = workspace / "docs" / "research" / "landscape.md"
    if not path.is_file():
        problems.append(_problem(
            "docs/research/landscape.md",
            "开放型目标缺少外部基线：没有同类产品/来源报告",
            "先完成发现切片：project-card.md + landscape.md（>=3 个同类产品、>=6 个真实 URL）"))
        return
    script = Path(root) / "scripts" / "check_sources.py"
    if not script.is_file():
        problems.append(_problem(
            str(script), "缺少来源校验器 scripts/check_sources.py，无法验证研究基线",
            "恢复原定来源校验器并重跑验收；不得跳过来源质量检查"))
        return
    rc, out = _run(f"python3 {shlex.quote(str(script))} docs/research/landscape.md "
                   "--min-products 3 --min-urls 6 --min-domains 3 "
                   "--require-text agent-stack", workspace, read_only_paths=(script.resolve(),))
    if rc != 0:
        problems.append(_problem(
            "docs/research/landscape.md",
            f"来源质量检查未通过：{' '.join(out.split())[:240]}",
            "补真实 URL、不同域名和同类产品行；不得用 example.com/占位链接"))


def _check_report_unresolved(report: str, problems: list[dict]) -> None:
    for line in str(report or "").splitlines():
        if _UNRESOLVED_RE.search(line):
            problems.append(_problem(
                "ASSEMBLY-REPORT.md",
                f"报告仍承认未解决/未完成项：{line.strip()[:180]}",
                "按原始交付范围修复该项并补验收证据；P0 未解决必须保持阻塞，不能关闭"))
            break


def _check_placeholder_content(workstreams: list, workspace: Path,
                               problems: list[dict]) -> None:
    for w in workstreams:
        for rel in (getattr(w, "write_set", None) or []):
            p = workspace / str(rel)
            text = _text(p)
            if not text:
                continue
            m = _PLACEHOLDER_RE.search(text)
            if m:
                problems.append(_problem(
                    str(rel), f"交付文件含占位/示例内容：{m.group(0)}",
                    "换成真实地址/数据；不能把 example/repo 当发布资产",
                    route_to=_route_to(str(rel), workstreams)))
            if _BARE_CHAT_HOME_RE.search(text):
                problems.append(_problem(
                    str(rel), "社区入口指向 discord.com/slack.com 通用首页",
                    "换成项目专属邀请链接或删除该入口",
                    route_to=_route_to(str(rel), workstreams)))


def _check_project_identity(project: dict, pname: str, workstreams: list,
                            workspace: Path, problems: list[dict]) -> None:
    if not pname:
        return
    for w in workstreams:
        for rel in (getattr(w, "write_set", None) or []):
            base = Path(str(rel)).name.lower()
            if not (base.startswith("readme") or "video_script" in base
                    or "demo" in base):
                continue
            text = _text(workspace / str(rel))
            if text and "Hermes Agent" in text and pname not in text:
                problems.append(_problem(
                    str(rel),
                    f"产物描述的是上游 Hermes Agent，不是本项目 {pname}",
                    "按项目事实重写：项目名、真实 CLI、真实能力边界",
                    route_to=_route_to(str(rel), workstreams)))


def _check_outreach_requirements(workstreams: list, topic_dir: Path,
                                 workspace: Path, problems: list[dict],
                                 external: dict) -> set[str]:
    ready_external: set[str] = set()
    for w in workstreams:
        if str(getattr(w, "approval", "") or "") == "external_contact":
            if _check_outreach(topic_dir, workspace, w, problems, external):
                ready_external.update(str(x) for x in w.requirement_ids)
    return ready_external


def _check_requirement_commands(requirements: list, ready_external: set[str],
                                report: str, workspace: Path, log,
                                problems: list[dict]) -> None:
    for r in requirements:
        rid = str(r.get("id") or "?")
        cls = str(r.get("req_class") or "")
        cmd = str(r.get("cmd") or "").strip()
        if cls in ("machine", "external_contact"):
            if not cmd:
                problems.append(_problem(
                    f"requirement {rid}", f"{cls} 需求缺验收 cmd",
                    "补齐原始需求的验收命令；不得用报告或文件存在代替"))
                continue
            if cls == "external_contact" and rid not in ready_external:
                problems.append(_problem(
                    f"requirement {rid}", "外联需求没有通过绑定、审批和证据检查的工作流",
                    "按原始需求绑定工作流，取得用户批准并补齐可核证据"))
                continue
            expect_rc = r.get("expect_rc", 0)
            if not isinstance(expect_rc, int) or isinstance(expect_rc, bool):
                problems.append(_problem(
                    f"requirement {rid}", "验收 expect_rc 必须是整数",
                    "恢复原始需求的预期退出码"))
                continue
            try:
                pattern = re.compile(r.get("expect_pattern") or "")
            except (re.error, TypeError) as exc:
                problems.append(_problem(
                    f"requirement {rid}", f"验收 expect_pattern 无效：{exc}",
                    "修复原始验收正则后重新验收；不得跳过输出检查"))
                continue
            from agent_stack.core import sandbox_policy as SPOLICY
            enabled, _required, sandbox_reason = SPOLICY.decision()
            if not enabled:
                log(f"  ! 原始验收命令没有 OS 沙箱：{sandbox_reason}")
            rc, out = _run(cmd, workspace)
            matched = pattern.search(out) is not None
            if rc != expect_rc or not matched:
                p = _problem(
                    f"requirement {rid}",
                    f"验收命令失败（rc={rc}，expect_rc={expect_rc}，"
                    f"输出匹配={matched}）：{' '.join(out.split())[:240]}",
                    f"按原始退出码和输出要求修到命令通过：{cmd[:160]}")
                # 原始命令进 repro：闸门缺陷的 where 是 `requirement r1`，
                # 归属工作流（谁的 write_set 该产出这个文件）只能靠它。
                p["repro"] = {"cmd": cmd, "rid": rid}
                problems.append(p)
        elif cls in ("simulated_user", "model"):
            if not re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(rid)}(?![A-Za-z0-9_.-])",
                             str(report or "")):
                problems.append(_problem(
                    "ASSEMBLY-REPORT.md",
                    f"报告没有覆盖需求 {rid}（{cls}）",
                    "在报告里逐条写明该需求的验收证据和结论"))


def _check_media_evidence(goal: str, workspace: Path,
                          problems: list[dict]) -> None:
    if not _MEDIA_RE.search(goal or ""):
        return
    raw = (list(workspace.glob("assets/*.mp4"))
           + list(workspace.glob("assets/*.mov"))
           + list(workspace.glob("recordings/*")))
    evidence = workspace / "docs" / "media-evidence.md"
    if not raw and not evidence.is_file():
        problems.append(_problem(
            "assets / docs/media-evidence.md",
            "视频/演示类交付没有原始录制或媒体证据，只有文件存在不算",
            "保存原始录屏/会话日志/逐帧映射，或写 docs/media-evidence.md "
            "说明时长、来源、录制命令"))


def check(*, topic: str, goal: str, report: str, workspace: Path,
          workstreams: list, delivery: dict, log=None) -> list[dict]:
    """返回阻塞性缺陷列表。空 = 客观闸门通过。"""
    log = log or (lambda m: None)
    delivery = delivery or {}
    has_outreach = any(
        str(getattr(w, "approval", "") or "") == "external_contact"
        for w in workstreams)
    if not delivery and not has_outreach:
        return []
    workspace = Path(workspace)
    topic_dir = workspace.parent
    problems: list[dict] = []

    if delivery and not str(report or "").strip():
        problems.append(_problem(
            "ASSEMBLY-REPORT.md",
            "交付契约 topic 没有汇总报告，终审没有可核的交付说明",
            "让汇总者产出 ASSEMBLY-REPORT.md，逐条说明需求/证据/未完成项"))

    # 1) 报告自己承认未解决的 P0 / 草案状态
    _check_report_unresolved(report, problems)

    # 2) 交付文件里的占位/示例地址
    _check_placeholder_content(workstreams, workspace, problems)

    # 3) 项目身份：README/演示不能写成上游 Hermes
    project = delivery.get("project") or {}
    pname = str(project.get("name") or "").strip()
    _check_project_identity(project, pname, workstreams, workspace, problems)

    # 4) 外联先验证绑定、审批和证据；这里只验收，不发送消息。
    requirements = delivery.get("requirements") or []
    external = {str(r["id"]): r for r in requirements
                if r.get("req_class") == "external_contact" and r.get("id")}
    ready_external = _check_outreach_requirements(
        workstreams, topic_dir, workspace, problems, external)

    # 5) 原始需求验收命令：在合并工作区里真的跑。
    _check_requirement_commands(
        requirements, ready_external, report, workspace, log, problems)

    # 6) 发现切片的研究基线（只在 m0 要求；后续切片 workspace 独立）
    if delivery.get("requires_sources"):
        _check_sources(workspace, str(project.get("root") or ""), problems)

    # 7) 视频/演示：不能只有合成 GIF
    _check_media_evidence(goal, workspace, problems)

    if problems:
        log(f"  ⊘ 交付闸门拦下 {len(problems)} 项："
            f"{problems[0]['what'][:120]}")
    return problems


__all__ = ["check"]
