"""立项 —— 探索者提案 ⇄ 检查者评估，通过了才变成 topic。

用户的要求：
「自主探索agent发现问题，方向目标等。（跟检查agent讨论，比如探索agent搜索了
网页，github等等，发现有个项目如果应用到设备会更好。然后发送给检查者，
检查者去检查分析是否真正的会更好，是否不会影响系统运行，是否有冲突等等
类似问题，然后给探索者反馈和优化方向。如果没有问题，将目标和topic等内容
发入系统）」

为什么要这道闸
------------
没有它，自主线会变成"想到什么做什么"：一个模型读了两篇博客就提议重写
整个调度层，系统照着做，三轮之后发现方向从一开始就错了。这道闸的成本是
一到两次模型调用，省下的是整条流水线。

检查者在这个判位要回答四个问题（见 `roles/checker.md` 的"交接·探索后"）：
  1. 方向是否与既有工作重复
  2. 是否有价值（带来新信息，还是换个说法重述现状）
  3. 是否值得推荐给下一环节（能不能落成可验证的改动）
  4. 是否完整（该查的证据查了没有，结论有没有出处）

**还要回答"会不会弄坏系统"**——这是用户明确要求的。所以 `material()` 里
必须附上"这条改动会碰到的路径"与"当前系统里同名的东西"，否则检查者
只能凭想象判断冲突。
"""

from __future__ import annotations

import json
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime

from agent_stack.contracts import (
    Finding,
    LoopOutcome,
    Origin,
    ReviewGate,
    Topic,
    TopicPhase,
    Verdict,
)
from agent_stack.flow import intake
from agent_stack.flow.review_loop import LoopResult, record, review_loop
from agent_stack.runtime import shutdown as SHUTDOWN
# life 根推导的唯一出处（原三份逐字重复的 _life/_life_dir 之一，2026-11-15 收编）。
from agent_stack.runtime.paths import hermes_dir as _hermes_dir
from agent_stack.runtime.paths import life_dir as _life_dir
from agent_stack.store.topic import TopicStore


@dataclass
class FindingUnit:
    """一个待审的发现。`revise()` 会让探索者**带着意见重新查一遍**。"""

    finding: Finding
    explorer: object
    seed: str = ""
    context: str = ""
    cwd: object = "."
    store: object = None
    log: object = None
    gate: str = ReviewGate.DISCOVERY.value
    #: 返工时也走并行分片（与首轮同一口径）。默认 False：直接构造
    #: FindingUnit 的单测/降级路径保持"一次 revise = 一次探索"；生产路径由
    #: `run(fanout=True)` 显式打开。
    fanout: bool = False
    max_streams: int = 4

    accepted: bool = False
    revisions: int = 0
    #: 审查协议成员：`revise()` 期间探索者没跑成（会话死了 / 空手而归）。
    infra: bool = False
    history: list[Finding] = field(default_factory=list)

    def material(self) -> str:
        """检查者看到的东西。**必须包含"会碰到哪"**，否则判不了冲突。"""
        base = self.finding.material()
        extra = [
            "\n## 判这一条时要回答的四件事\n"
            "1. 与既有工作是否重复\n"
            "2. 是否有价值（有没有带来新信息）\n"
            "3. 能不能落成**可验证**的改动\n"
            "4. 证据是否足够（每条结论有没有出处）\n\n"
            "## 额外要求（本系统的硬约束）\n"
            "- **会不会弄坏系统**：预计改动的路径是否命中冻结区、"
            "是否与正在跑的工作流写集冲突\n"
            "- **有没有更简单的做法**：能不能不改代码就达成同样的收益\n"
            "- 判不过时，必须给出**优化方向**（往哪个方向再查一次），"
            "而不是只说\"证据不足\"\n",
        ]
        return base + "".join(extra)

    def revise(self, v: Verdict) -> bool:
        """带着检查意见重新探索。返回 False = 改不动（或探索者没产出）。

        轮数不在这里数：`review_loop(max_rounds=…)` 是唯一的上限，它读面板的
        `flow.review_rounds`。这里原来私藏 `>= 2`，会让面板调到 6 也在第 3 轮
        报"改不动了"——把预算问题伪装成产物问题。
        """
        self.revisions += 1
        self.history.append(self.finding)
        fb = v.feedback_text()
        if self.fanout:
            new = _fanout(explorer=self.explorer, seed=self.seed,
                          context=self.context, feedback=fb,
                          cwd=self.cwd, store=self.store, log=self.log,
                          limit=self.max_streams)
        else:
            new = self.explorer.discover(
                seed=self.seed,
                context=self.context,
                feedback=fb,
                cwd=self.cwd, store=self.store, log=self.log)
        if new is None:
            # 探索者这一版**没交出东西**。它既可能是会话死了，也可能是
            # 输出了不可解析的东西——两种都不是"这条发现不好"：判 BLOCKED 会把
            # 一个从没成形的东西钉死在产物账上。交给 runner 数连续次数。
            self.infra = True
            return False
        self.finding = new
        _harvest_extras(new, self.log)
        return True

    def accept(self) -> None:
        self.accepted = True

    @property
    def producer_model(self) -> str:
        """这条发现由哪个模型写出（返工后会换，读的是**当前**那份 finding）。"""
        return self.finding.producer_model


@dataclass
class DiscoveryResult:
    finding: Finding | None = None
    loop: LoopResult | None = None
    topic: Topic | None = None
    #: 一句话说明这一轮为什么没产出（进 runner 的 infra 账与日志）。
    note: str = ""

    @property
    def ok(self) -> bool:
        return self.finding is not None and bool(self.loop and self.loop.passed)


def _harvest_extras(f, log=None) -> int:
    """把发现里顺带记录的其他可能性收进自主线种子库（探索者也能提议）。

    用户口径（2026-11-07）：不光管理者能提议，探索者也要能提议 topic。
    探索者查 A 时经常路过 B——不收下来就丢在会话里了。只入库**不立项**：
    它们走和管理者提议同一条路（`_pick_seed` → 探索 → 检查者评估 → 立项），
    探索者同样没有"自己说了算"的写入路径。
    """
    log = log or (lambda m: None)
    props = getattr(f, "extra_proposals", None) or []
    if not props:
        return 0
    try:
        from agent_stack.flow.autonomy_state import note_explorer_proposals
        return note_explorer_proposals(props, log=log)
    except Exception as exc:  # noqa: swallow（种子库写不进只丢几条线索：本次发现与立项照常走完；autonomy 流水行会缺这一条，下次探索还能再发现）
        log(f"  ! 顺带提议入种子库失败（不阻断本次发现）：{type(exc).__name__}: {exc}")
        return 0


def save_finding(store: TopicStore, topic: str, finding: Finding) -> None:
    """把**通过审查的**发现落到 topic 目录，供规划与后续审计读取。

    为什么必须落盘：发现是整条流水线里最贵的一次调研（联网/读仓库/多来源），
    而以前它只把 `proposal` 一句话变成 goal，problem/evidence/risks/alternatives
    全部留在内存里，进程重启就没了——规划者只能从零再想一遍，用户要求的
    "在已有成果基础上开发"在这里断掉。`finding.json` 是只读事实，不改状态机。
    """
    try:
        p = store.dir(topic) / "finding.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(finding.to_dict(), ensure_ascii=False, indent=1)
                     + "\n", encoding="utf-8")
    except OSError:  # noqa: swallow（落盘失败只丢规划材料：本次规划照常，可从事件账复盘）
        pass


def load_finding(store: TopicStore, topic: str) -> Finding | None:
    try:
        d = json.loads((store.dir(topic) / "finding.json").read_text(
            encoding="utf-8"))
    except (OSError, ValueError):  # noqa: swallow（没有/坏文件 = 没有发现可用，规划退回普通路径）
        return None
    return Finding.from_dict(d) if isinstance(d, dict) else None


def finding_context(f: Finding) -> dict:
    """Finding 的有界结构化投影：进根 Unit inherit_context 的形状。

    以前立项只取 proposal 前 400 字作 goal，evidence/risks/
    alternatives/touched_paths 落 finding.json 后无人读——规划者
    从零再调研一遍且漂移。这里给字段预算 + 截断留痕，父级 prompt
    的 compact_context 会原样带上（finding 键）。
    """
    def ls(xs, cap, width=300):
        items = [str(x).strip()[:width] for x in (xs or [])
                 if str(x or "").strip()]
        return items[:cap], max(0, len(items) - cap)

    out: dict = {"schema": "finding_context_v1", "id": f.id,
                 "source": f.source, "author": f.author,
                 "producer_model": f.producer_model,
                 "problem": str(f.problem or "")[:1200],
                 "proposal": str(f.proposal or "")[:2000],
                 "expected_benefit": str(f.expected_benefit or "")[:600],
                 "effort": str(f.effort or "medium")}
    dropped = {}
    for key, cap in (("evidence", 12), ("risks", 8),
                     ("alternatives", 8), ("touched_paths", 16),
                     ("new_dimensions", 6)):
        vals, over = ls(getattr(f, key, []), cap)
        out[key] = vals
        if over:
            dropped[key] = over
    if dropped:
        out["truncated"] = dropped
    return out


_BRIEF_FINDING_MARK = "<!-- finding-context -->"


def inject_finding_context(store: TopicStore, topic: str) -> bool:
    """把 finding.json 注入根 Unit 上下文 + BRIEF.md 附节（幂等）。

    生产路径：discovery 立项后调用。load_finding 以前无生产调用方，
    finding.json 是写-only。注入失败返回 False 不阻断立项（材料
    仍在 finding.json 可审计），成功落事件留痕。
    """
    f = load_finding(store, topic)
    if f is None:
        return False
    ctx = finding_context(f)
    ok = False
    try:
        from agent_stack.store.quad import QuadStore
        qs = QuadStore(store, topic)
        t = store.load(topic)
        root_id = str(getattr(t, "unit_id", "") or "")
        if root_id:
            root = qs.load(root_id)
            merged = dict(root.inherit_context or {})
            if merged.get("finding") != ctx:
                merged["finding"] = ctx
                qs.update(root_id, expected_rev=root.rev,
                          inherit_context=merged)
            ok = True
    except Exception:  # noqa: BLE001  # noqa: swallow（注入失败不阻断立项，finding.json 仍在）
        ok = False
    try:
        brief = store.dir(topic) / "BRIEF.md"
        if brief.is_file():
            text = brief.read_text(encoding="utf-8", errors="replace")
            if _BRIEF_FINDING_MARK not in text:
                section = (
                    f"\n\n{_BRIEF_FINDING_MARK}\n"
                    "## 立项发现（探索者证据包，规划须在此基础上推进）\n"
                    f"- 问题：{ctx['problem']}\n"
                    f"- 预期收益：{ctx['expected_benefit'] or '（未提供）'}\n"
                    + "".join(f"- 证据：{e}\n" for e in ctx["evidence"][:8])
                    + "".join(f"- 风险：{r}\n" for r in ctx["risks"][:6])
                    + "".join(f"- 备选：{a}\n"
                              for a in ctx["alternatives"][:6])
                    + (f"- 预计触及：{'；'.join(ctx['touched_paths'])}\n"
                       if ctx["touched_paths"] else ""))
                brief.write_text(text.rstrip() + section, encoding="utf-8")
            ok = True
    except OSError:  # noqa: swallow（BRIEF 附节失败不阻断，根上下文注入已尝试）
        pass
    if ok:
        try:
            store.append_event(topic, {
                "event": "topic.finding.injected", "finding_id": f.id,
                "evidence": len(ctx["evidence"]),
                "risks": len(ctx["risks"]),
                "touched_paths": len(ctx["touched_paths"])})
        except Exception:  # noqa: BLE001  # noqa: swallow（事件失败不回滚注入）
            pass
    return ok


# ── 并行发现扇出 ────────────────────────────────────────────
# 用户口径（2026-11-13）："接到一个项目，先调研——搜索清楚可用工具、项目、
# 需要的资料等等，尽可能多和优秀的基础上，再规划、执行……"
#
# 一个探索者会话既查本机、又查 GitHub、又读文档，最后往往只交出一份
# 泛泛的报告：上下文被三件事互相挤，且一个模型只能从一个角度想。这里把
# 发现拆成**固定的三个独立分片**，每个分片一个 explorer 会话并行跑，最后
# 由控制面合并成一份 Finding 交给检查者。分片之间不共享写集、不共享会话，
# 一条分片失败不会让整次调研归零。
_RESEARCH_SCOPES = (
    {
        "key": "assets",
        "title": "本机资产与可复用实现",
        "goal": "只查本机：本仓库现有模块/脚本/配置、已安装工具与 skill、"
                "相邻项目与历史交付。列出可直接复用的路径、命令、限制和"
                "已验证的用法；不要从零设计。",
    },
    {
        "key": "external",
        "title": "外部方案、项目与竞品",
        "goal": "只查外部：GitHub / 开源项目 / 商业产品 / 标准 / 最佳实践。"
                "列出可复用项目、许可证、维护状态、成本、与目标的差距，"
                "至少给两个独立来源。",
    },
    {
        "key": "materials",
        "title": "资料、接口与约束",
        "goal": "只查完成任务所需的具体资料：官方文档、API 契约、版本、"
                "数据源、示例、依赖、合规/成本限制。把未知和风险明确写出来。",
    },
)

#: 领域分片：目标里命中这些词时额外加一片，专门查这个领域的工具链。
_DOMAIN_SCOPES = (
    (("视频", "演示", "gif", "录屏", "video", "demo", "宣传片"),
     {"key": "media", "title": "媒体制作与录制工具链",
      "goal": "只查媒体/演示链路：录屏、剪辑、字幕、转码、配音、素材授权、"
              "可重复的录制命令与证据格式。给出本机可用的工具和命令。"}),
    (("部署", "systemd", "docker", "运维", "deploy", "上线", "服务"),
     {"key": "deploy", "title": "部署与运维约束",
      "goal": "只查部署/运维：目标环境、服务单元、端口、依赖、回滚、"
              "监控、权限和资源限制。给出可执行的部署与验证步骤。"}),
    (("前端", "ui", "页面", "界面", "dashboard", "控制台"),
     {"key": "ux", "title": "界面与交互参考",
      "goal": "只查界面/交互：同类产品、信息架构、视觉规范、可访问性、"
              "响应式与性能约束。给出可复用的设计模式和参考链接。"}),
    (("数据", "爬", "采集", "dataset", "数据库", "api"),
     {"key": "data", "title": "数据来源与契约",
      "goal": "只查数据：可用数据源、字段/接口契约、许可证、更新频率、"
              "质量与缺失、采集/清洗工具。给出可核对的样本与限制。"}),
)


def scopes_for(goal: str, *, limit: int = 4) -> list[dict]:
    """按目标挑调研分片：三个固定分片 + 最多一个领域分片。"""
    out = [dict(x) for x in _RESEARCH_SCOPES]
    low = str(goal or "").lower()
    for keys, scope in _DOMAIN_SCOPES:
        if any(k.lower() in low for k in keys):
            out.append(dict(scope))
            break
    return out[:max(1, int(limit or 4))]


def _scope_seed(seed: str, scope: dict) -> str:
    return (
        f"# 总目标\n{seed}\n\n"
        f"# 你只负责的调研分片：{scope['title']}\n{scope['goal']}\n\n"
        "# 分片纪律\n"
        "- 只回答本分片；不要重复别的分片的工作。\n"
        "- 每条结论都带出处（URL / 文件:行号 / 实测数字）。\n"
        "- 至少查两个独立来源；查不到就写“未找到”，不要编。\n"
        "- 最后按 JSON schema 输出 Finding。"
    )


def _uniq(items, cap: int = 60) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for x in items or []:
        s = str(x).strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
        if len(out) >= cap:
            break
    return out


def _merge_streams(scopes: list[dict], findings: list[Finding]) -> list[dict]:
    streams = []
    for scope, f in zip(scopes, findings):
        if f is None:
            continue
        streams.append({
            "key": scope.get("key") or "",
            "scope": scope.get("title") or "",
            "model": f.producer_model or "",
            "problem": f.problem,
            "proposal": f.proposal,
            "expected_benefit": f.expected_benefit,
            "evidence": list(f.evidence or [])[:20],
            "risks": list(f.risks or [])[:12],
        })
    return streams


def _merge_effort(findings: list[Finding]) -> str:
    effort_order = {"small": 0, "medium": 1, "large": 2}
    effort = max((f.effort for f in findings if f.effort),
                 key=lambda x: effort_order.get(str(x), 1), default="medium")
    return str(effort or "medium")


def _merge_extras(findings: list[Finding]) -> list:
    extras = []
    for f in findings:
        extras.extend(f.extra_proposals or [])
    return extras


def _scope_problem_lines(scopes: list[dict],
                         findings: list[Finding]) -> list[str]:
    """按 scope 标题拼装非空 problem 行，保留分片出处。"""
    return [f"[{s['title']}] {f.problem}"
            for s, f in zip(scopes, findings)
            if f is not None and f.problem]


def _scope_proposal_blocks(scopes: list[dict],
                           findings: list[Finding]) -> list[str]:
    """按 scope 标题拼装非空 proposal 块。"""
    return [f"### {s['title']}\n{f.proposal}"
            for s, f in zip(scopes, findings)
            if f is not None and f.proposal]


def _merge_source(good: list[Finding]) -> str:
    """多分片标 multi，单分片沿用其 source（缺省 repo）。"""
    if len(good) > 1:
        return "multi"
    return good[0].source or "repo"


def _merge_findings(findings: list[Finding], scopes: list[dict], *,
                    seed: str = "") -> Finding | None:
    """把多个分片合并成一份可审查的 Finding（不丢出处、不选边）。"""
    good = [f for f in findings if f is not None]
    if not good:
        return None
    by_model = _uniq([f.producer_model for f in good], cap=12)
    problems = _scope_problem_lines(scopes, findings)
    proposals = _scope_proposal_blocks(scopes, findings)
    benefits = _uniq([f.expected_benefit for f in good], cap=12)
    risks = _uniq([r for f in good for r in f.risks], cap=80)
    alts = _uniq([a for f in good for a in f.alternatives], cap=60)
    paths = _uniq([p for f in good for p in f.touched_paths], cap=80)
    evidence = _uniq([e for f in good for e in f.evidence], cap=120)
    extras = _merge_extras(good)
    return Finding(
        id=f"f-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}",
        source=_merge_source(good),
        problem=("\n\n".join(problems) or str(seed))[:3000],
        evidence=evidence,
        proposal=("\n\n".join(proposals))[:4000],
        expected_benefit="；".join(benefits)[:1200],
        risks=risks,
        alternatives=alts,
        effort=_merge_effort(good),
        touched_paths=paths,
        created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        author="explorer",
        producer_model=(by_model[0] if by_model else ""),
        extra_proposals=extras[:2],
        streams=_merge_streams(scopes, findings),
    )


def _workers_for(scopes: int, log) -> int:
    """发现扇出的实际并行数：意愿 4，但先过内存闸。"""
    try:
        from agent_stack.runtime import capacity as CAP
        # 利用率闸口径（2026-11-22）：不再按每会话 EMA 预估折算——
        # 真闸=MemAvailable≤保留线；并发数由意愿与保险丝定。
        n, why = CAP.plan_parallelism(
            requested=scopes, wave_width=scopes,
            avail_mb=CAP.mem_available_mb(), cores=os.cpu_count() or 1)
        if n <= 0:
            log(f"  ⇣ 发现扇出内存不足（{why}），退回串行")
            return 1
        if n < scopes:
            log(f"  ⇣ 发现扇出压到 {n} 路（意愿 {scopes}）：{why}")
        return n
    except Exception:  # noqa: BLE001（算不出来就按 2 路保守跑）
        return min(scopes, 2)


def _fanout(*, explorer, seed: str, context: str, feedback: str, cwd,
            store, log, limit: int = 4) -> Finding | None:
    """并行跑多个探索分片，合并成一份 Finding。"""
    log = log or (lambda m: None)
    scopes = scopes_for(seed, limit=limit)
    if len(scopes) <= 1:
        return explorer.discover(seed=seed, context=context, feedback=feedback,
                                 cwd=cwd, store=store, log=log)
    findings: list[Finding | None] = [None] * len(scopes)
    workers = _workers_for(len(scopes), log)
    log(f"  · 发现扇出：{len(scopes)} 个分片、{workers} 路并行调研"
        f"（{', '.join(s['title'] for s in scopes)}）")

    def _one(i: int, scope: dict) -> tuple[int, Finding | None]:
        try:
            f = explorer.discover(
                seed=_scope_seed(seed, scope), context=context,
                feedback=feedback, cwd=cwd, store=store, log=log)
        except Exception as exc:  # noqa: BLE001（一个分片崩了不能带走整次调研）
            log(f"  ! 分片 {scope['title']} 失败：{type(exc).__name__}: {exc}")
            f = None
        if f is None:
            log(f"  ! 分片 {scope['title']} 没产出可用发现")
        else:
            log(f"  ✓ 分片 {scope['title']} 完成"
                f"（{len(f.evidence or [])} 条证据）")
        return i, f

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_one, i, s) for i, s in enumerate(scopes)]
        for fut in as_completed(futs):
            i, f = fut.result()
            findings[i] = f
    return _merge_findings(findings, scopes, seed=seed)


def run(*, seed: str, context: str = "", explorer=None, checker=None,
        store: TopicStore | None = None, cwd=".", max_rounds: int = 3,
        create_topic: bool = True, origin: str = Origin.AUTONOMOUS.value,
        topic_name: str = "", seed_feedback: str = "", log=None,
        fanout: bool = True, max_streams: int = 4,
        seed_class: str = "system") -> DiscoveryResult:
    """探索 → 检查 → （通过则）立项。

    `topic_name`：这条探索是为哪个 topic 跑的（runner 的 DISCOVERING 阶段）。
    只用来给审查结局落账本——自主线直接探索时没有 topic，留空就不写。
    `seed_feedback`：上一轮检查者挑了什么（跨 tick 承接）。少了它，探索者每次
    都从同一句种子重新想一遍，而那正是检查者已经判过"不行"的方向。
    `seed_class`：种子的类别。"system"（默认）=自身升级/能力扩展/已有项目
    相关，审查通过就自主立项；"personal"（2026-11-14 用户口径）=基于主人
    的项目/身份/个人信息产出的提案——与系统自身无关时**不自主立项**，
    落 needs-human 请示（要不要推进由主人拍板）。
    """
    from agent_stack.agents.checker import Checker
    from agent_stack.agents.explorer import Explorer

    log = log or (lambda m: None)
    store = store or TopicStore()
    explorer = explorer or Explorer()
    checker = checker or Checker(gate=ReviewGate.DISCOVERY.value, log=log)

    log(f"  · 探索：{seed[:80]}")
    if fanout:
        f = _fanout(explorer=explorer, seed=seed, context=context,
                    feedback=seed_feedback, cwd=cwd, store=store, log=log,
                    limit=max_streams)
    else:
        f = explorer.discover(seed=seed, context=context, cwd=cwd,
                              feedback=seed_feedback, store=store, log=log)
    if f is None:
        if SHUTDOWN.requested():
            # 会话压根没起（我们在收工）。记成 infra 会让一次重启累积成
            # "上游连续不可用"。
            log("  ⇢ 停止中：探索未起会话，本轮不判好坏")
            return DiscoveryResult(
                loop=LoopResult(outcome=LoopOutcome.STOPPED.value),
                note="停止中：探索未起会话")
        # 连材料都没有，就没有"这条发现好不好"可判。`LoopResult()` 的默认
        # outcome 是 INFRA —— runner 据此不烧 discovery_rounds，改数连续次数。
        log("  ⏸ 探索未产出可判的发现（这次调用没跑成），本轮不判好坏")
        return DiscoveryResult(loop=LoopResult(), note="探索未产出可判的发现")

    _harvest_extras(f, log)
    # **先落盘再送审**：检查者可能因为证据不足驳回，但规划者仍应看到这一轮
    # 已经查到的事实（至少比从零想好）。下一轮扇出会覆盖它。
    if topic_name:
        save_finding(store, topic_name, f)

    unit = FindingUnit(finding=f, explorer=explorer, seed=seed,
                       context=context, cwd=cwd, store=store, log=log,
                       fanout=fanout, max_streams=max_streams)
    res = review_loop(unit, checker, max_rounds=max_rounds, log=log)
    record(store, topic_name, unit.gate, res)
    log(f"  · 立项审查：{res.explain()}")

    if not res.passed:
        return DiscoveryResult(finding=unit.finding, loop=res)

    # **通过审查的发现必须落盘**：规划者要拿它当事实基础，而不是只看
    # `proposal` 一句话从零再想一遍。绑定到已有 topic（runner 的探索阶段）
    # 与新建 topic（自主立项）两条路都要存。
    if topic_name:
        save_finding(store, topic_name, unit.finding)
        inject_finding_context(store, topic_name)

    if not create_topic:
        return DiscoveryResult(finding=unit.finding, loop=res)

    goal = _goal_of(unit.finding)
    # 个人上下文提案的分类闸（2026-11-14 用户口径）：与自身升级/能力扩展/
    # 已有项目**无关**的，不自主立项——最小验证（审查）已做完，落
    # needs-human 请示主人；相关的照旧自主推进。
    if seed_class == "personal" and not _self_related(goal, unit.finding):
        _ask_owner(unit.finding, goal, log=log)
        return DiscoveryResult(finding=unit.finding, loop=res,
                               note="个人提案待主人批准（needs-human）")
    ir = intake.submit(
        goal, origin=origin, submitted_by=unit.finding.author or "explorer",
        channel="discovery", note=unit.finding.id, store=store,
        skip_complexity_gate=True)
    if ir.topic and ir.topic.name:
        # 幂等命中已开跑/已终态的 topic 时不回写：finding 文件与 finding_id
        # 只属于还没开跑的立项（同 `intake._submit_container` 的续提口径）。
        if ir.created or ir.topic.phase in (TopicPhase.RECEIVED.value,
                                             TopicPhase.TAGGED.value):
            save_finding(store, ir.topic.name, unit.finding)
            # 把 finding_id 绑到 topic 上：`_h_received` 见到它就直接进规划。
            # 不绑的话，自主立项的 topic 会因为没有 finding_id 再走一次探索——
            # 同一份发现被重复调研，最贵的一步付两遍。
            store.set_phase(ir.topic.name, ir.topic.phase,
                            finding_id=unit.finding.id)
            # 结构化注入根上下文/BRIEF：规划者拿到证据包而不是
            # 只剩 goal 前 400 字（load_finding 生产接线）。
            inject_finding_context(store, ir.topic.name)
    log(f"  ✓ 立项 topic={ir.topic.name}（{ir.topic.phase}）")
    return DiscoveryResult(finding=unit.finding, loop=res, topic=ir.topic)


def _goal_of(f: Finding) -> str:
    """把发现转成一句可执行的目标。

    只用 `proposal`，不拼接 `problem`：目标里混进"现状有多糟"会让规划者
    去修现状，而不是去做提议的那件事。
    """
    p = str(f.proposal or "").strip()
    if p:
        return p[:400]
    return str(f.problem or "").strip()[:400]


# ── 个人上下文提案（2026-11-14 用户口径）────────────────────
#: 与"自身升级/能力扩展/已有项目"相关 → 照旧自主立项；无关 → 请示主人。
#: 判据保守偏向"问"：吃不准就问，问错最多浪费主人一次点击。
_SELF_RX = re.compile(
    r"agent-?stack|hermes|llmhub|工作流|巡检|供给|排程|推进器|自主线|"
    r"能力扩展|自身升级|skill|插件|console|dashboard|topics/|life/|"
    r"树莓派|raspberry|pi 5", re.I)


def _self_related(goal: str, f: Finding) -> bool:
    """这个提案是否与系统自身/已有项目相关（相关=照旧自主推进）。"""
    text = goal + " " + " ".join(str(x) for x in (f.touched_paths or []))
    if _SELF_RX.search(text):
        return True
    for p in f.touched_paths or []:
        root = str(p).lstrip("./").split("/")[0].lower()
        if root in ("src", "config", "scripts", "bin", "tests", "docs",
                    "roles", "dashboard"):
            return True
    return False


def _ask_owner(f: Finding, goal: str, *, log=None) -> None:
    """个人提案落 needs-human 请示行：要不要推进由主人拍板。

    行内带可直接立项的 `goal` 全文与最小验证证据；主人点「已处理」并写
    note（推进/批准/同意 → 立项；不 → 归档）。消费端在
    autonomy._consume_personal_proposals，按 sig 幂等。
    """
    import hashlib
    import time as _t

    from agent_stack.flow.human_decision import build_decision
    from agent_stack.ports import state as PSTATE
    from agent_stack.store.topic import now as _now
    sig = hashlib.sha256(
        json.dumps({"title": goal, "day": _t.strftime("%Y-%m-%d")},
                   ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16]
    row = {
        "at": _now(), "first_seen": _now(),
        "kind": "personal-proposal", "by": "autonomy-personal", "topic": "",
        "sig": sig,
        "problem": goal[:160],
        "reason": ("自主探索基于主人的项目/身份/个人信息产出、且与系统自身"
                   "升级无关的提案（口径：这类要问主人）。已过检查者评审"
                   "（最小验证）。"),
        "needs": "请决定推进还是不做（驾驶舱点选项即落账；"
                 "旧路径点「已处理」写 note 含「推进」/「不」仍兼容）",
        "decision": build_decision(
            question=f"这个个人提案要推进吗：{goal[:120]}",
            options=[
                {"id": "approve", "label": "推进",
                 "effect": "按提案目标自主立项交付（已过检查者评审）"},
                {"id": "reject", "label": "不做",
                 "effect": "归档该提案，不立项；同类探索不再叠加请示"},
            ],
            default_if_no_decision="提案一直挂着等你拍板，"
                                   "系统不立项、也不再叠加新个人提案"),
        "goal": goal,
        "evidence": [str(x)[:200] for x in (f.evidence or [])[:4]],
        "expected_benefit": str(f.expected_benefit or "")[:300],
        "risks": [str(x)[:200] for x in (f.risks or [])[:3]],
        "effort": str(f.effort or "medium"),
    }
    PSTATE.JsonState(_life_dir()).append("needs-human.jsonl", row)
    log and log(f"  ？个人提案落 needs-human（sig={sig}），待主人拍板：{goal[:80]}")


def personal_seed(*, log=None) -> str:
    """从主人的身份/项目/个人信息里造一条探索种子。

    原料：SOUL.md（身份/项目/偏好）、knowledge 索引标题、deliverables 归档
    名。种子只负责"往哪看"，不下结论——研究由探索者做，最小验证由检查者
    做，推进与否由主人定。
    """
    facts: list[str] = []
    soul = _hermes_dir() / "SOUL.md"
    try:
        # 分段优选（2026-11-14）：项目/身份/目标段优先，密钥/安全规则段
        # 排除——实测 SOUL.md 前段全是机器凭证纪律，直接取前 N 行会把
        # 种子变成一堆"不得打印密钥"。
        header = ""
        picked: list[str] = []
        for ln in soul.read_text(encoding="utf-8", errors="replace").splitlines():
            if ln.startswith("#"):
                header = ln.lstrip("# ").strip()
                continue
            t = ln.strip().lstrip("#-·* ").strip()
            if not (8 <= len(t) <= 120) or t.startswith("<"):
                continue
            if re.search(r"密钥|凭证|规则|安全|禁止|token|password", header + t, re.I):
                continue
            if header and re.search(r"项目|身份|目标|关于|偏好|owner|project|user", header, re.I):
                picked.append(t)
            elif not picked:
                picked.append(t)   # 没有明确分段时退回旧行为
            if len(picked) >= 12:
                break
        facts.extend(picked)
    except OSError:  # noqa: swallow（没有 SOUL.md=没有个人原料，种子退空）
        pass
    kdir = _life_dir() / "knowledge"
    try:
        for p in sorted(kdir.glob("*.md"))[:24]:
            try:
                head = p.read_text(encoding="utf-8", errors="replace")[:400]
                title = next((ln.lstrip("# ").strip() for ln in
                              head.splitlines() if ln.startswith("#")), "")
                if title:
                    facts.append(f"知识库条目《{title[:60]}》")
            except OSError:  # noqa: swallow（单个文件读不到跳过）
                continue
    except OSError:  # noqa: swallow（没有 knowledge 目录同上）
        pass
    if not facts:
        return ""
    body = "\n".join(f"- {x}" for x in facts[:14])
    return (
        "基于主人的以下身份/项目/个人信息（来自 SOUL.md 与知识库）：\n"
        f"{body}\n\n"
        "找出一个**与 agent-stack 系统自身升级无关**的外部机会或项目点子："
        "它应该能帮到主人的个人事务、已有项目或身份经营（注意：改进本系统"
        "自身的属于系统升级类，不算）。请做最小验证：有没有现成方案、"
        "能不能在树莓派上落地、要花多少工夫；证据给出来源。"
        "这份提案会先请示主人，批准后才推进。"
    )


__all__ = ["FindingUnit", "DiscoveryResult", "run", "personal_seed"]
