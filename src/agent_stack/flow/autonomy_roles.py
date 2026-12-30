"""自主双角色：探索者向外，管理者向内。

用户定义（2026-12-19）：
- **探索者 = 高强度上网者**。拿现有项目 / GitHub / 论文 / 官方文档等
  外部资料与自身对比，看哪些想法、代码、任何东西值得学习复用，
  获取外部资料来优化自身。
- **管理者 = 向内思考者**。监控和思考自身内部项目与系统，看是否有
  任何提高，提出新观点。

两条线产出**同一种结构化提议**进同一个队列，来源字段区分
``origin_kind=external|internal``；提议不直接立项，统一经
``_pick_seed`` → discovery 检查者 → Quad intake 落地（生产/判断分离）。

本模块是确定性管线 + 一个有界模型缝：
- 探索者：能力缺口 → 结构化研究任务 → 协议化 fetcher（可注入）取外部
  资料（限速 + 缓存 + 来源标注）→ 对比分析 → 结构化提议
  （adopt/adapt/reject）。对比分析默认走执行壳模型会话做深度对比
  （:func:`make_model_analyzer`，每任务至多一次会话、文档/字符有界）；
  模型不可用/输出不可解析/引用了未取到的来源时，明确降级到确定性
  相关性评估并在提议 ``analyzer`` 字段标注，**绝不伪造外部证据**。
  无网 / fetcher 失败 = 明确降级（``degraded=True`` + 原因）。
- 管理者：读自身指标（attempt 账本、失败模式、预算、checker 分歧、
  停滞、代码规模/复杂度）→ 阈值规则产出内部提议（证据数字 + 根因假设）。
  指标不足时不硬凑提议。
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shutil
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime
from pathlib import Path

from agent_stack.contracts import TopicPhase
from agent_stack.contracts.unit import QuadPhase
from agent_stack.flow.attempt_ledger import read_attempts, summarize
from agent_stack.flow.progress_ledger import assess, novelty
from agent_stack.ports import process as PPROC
from agent_stack.runtime.paths import home, life_dir, stack_root
from agent_stack.store.topic import TopicStore, now

# ── 提议结构 ────────────────────────────────────────────────
REUSE_MODES = ("adopt", "adapt", "reject")
ORIGIN_KINDS = ("external", "internal")

#: 提案字段单一事实源：normalize 产出、evolution 账本、autonomy 投影与
#: seed 装配共用同一张表。以前三处各写一份白名单且都漏掉
#: alternatives/touched_paths/new_dimensions/producer_model——normalize
#: 保住的字段在入账时被丢，frozen 检查只能扫正文，触冻结区提案正文
#: 不写路径就自动入选。新增字段只改这里。
PROPOSAL_FIELDS = (
    "id", "source", "author", "origin_kind", "problem", "proposal",
    "evidence", "sources", "diff_vs_self", "reuse_mode",
    "root_cause", "expected_benefit", "cost", "risks", "theme",
    "analyzer", "alternatives", "touched_paths", "new_dimensions",
    "producer_model", "created_at", "effort", "extra_proposals",
    "streams", "completeness", "experiment", "parent_id",
    "variant_note",
)

#: 一条可审查提案应带的字段（manager/explorer schema 要求面）。
#: 缺失不拒绝入库（探索者顺带提议常缺），但必须显式标注完整性，
#: 检查者与评分能区分"查过没有风险"与"根本没填"。
PROPOSAL_REQUIRED_FIELDS = (
    "evidence", "risks", "alternatives", "touched_paths",
    "expected_benefit",
)


def proposal_completeness(prop: dict) -> dict:
    """提案字段完整性：{complete, missing[]}。空列表/空串 = 缺失。"""
    missing = [k for k in PROPOSAL_REQUIRED_FIELDS
               if not (prop or {}).get(k)]
    return {"complete": not missing, "missing": missing}


def _proposal_ls(raw: dict, key: str, cap: int = 6, width: int = 600) -> list[str]:
    v = raw.get(key) or []
    if isinstance(v, str):
        v = [v]
    out = []
    for x in v if isinstance(v, (list, tuple)) else []:
        if isinstance(x, dict):
            # dict 条目取文本键，不把 Python repr 当证据存进队列。
            x = next((x[k] for k in ("url", "path", "text", "evidence",
                                     "problem", "title")
                      if str(x.get(k) or "").strip()), "")
        text = str(x or "").strip()
        if text:
            out.append(text[:width])
        if len(out) >= cap:
            break
    return out


def _proposal_dicts(raw: dict, key: str, cap: int) -> list[dict]:
    v = raw.get(key)
    return [dict(x) for x in v[:cap] if isinstance(x, dict)] \
        if isinstance(v, list) else []


def _proposal_sources(raw: dict) -> list[dict]:
    sources = []
    for s in (raw.get("sources") or [])[:8]:
        if isinstance(s, dict) and str(s.get("url") or "").strip():
            sources.append({
                "kind": str(s.get("kind") or "web")[:32],
                "url": str(s["url"]).strip()[:600],
                "title": str(s.get("title") or "")[:200],
                "fetched_at": str(s.get("fetched_at") or "")[:32],
                "snippet": str(s.get("snippet") or "")[:600],
            })
        elif isinstance(s, str) and s.strip().startswith("http"):
            sources.append({"kind": "web", "url": s.strip()[:600],
                            "title": "", "fetched_at": "", "snippet": ""})
    return sources


def _proposal_reuse(raw: dict, origin_kind: str) -> tuple[str, str]:
    reuse = str(raw.get("reuse_mode") or "").strip().lower()
    note = ""
    if origin_kind == "external" and reuse not in REUSE_MODES:
        if reuse:
            note = f"reuse_mode 非法值 {reuse!r} 已降为 adapt"
        reuse = "adapt"
    return (reuse if origin_kind == "external" else ""), note


def _pstr(raw: dict, *keys: str, cap: int | None = None) -> str:
    """取第一个真值字段并可选截断；全空返回 ""。

    等价于原内联的 ``str(raw.get(k) or "")``（指定 cap 时再 ``[:cap]``），
    但支持多个回退键（如 cost 回退 effort），避免每个字段都写一遍 ``or``。
    """
    for key in keys:
        value = raw.get(key)
        if value:
            text = str(value)
            return text[:cap] if cap is not None else text
    return ""


def _build_proposal_dict(raw: dict, *, problem: str, proposal: str,
                        origin_kind: str, author: str, sources: list,
                        reuse: str, risks: list) -> dict:
    """把已校验/归一化的字段组装成统一 proposal 结构（纯字段映射）。"""
    return {
        "id": str(raw.get("id") or "") or _proposal_id(origin_kind, problem),
        "source": author, "author": author, "origin_kind": origin_kind,
        "problem": problem[:1200], "proposal": proposal[:1200],
        "evidence": _proposal_ls(raw, "evidence"), "sources": sources,
        "diff_vs_self": _pstr(raw, "diff_vs_self", cap=800),
        "reuse_mode": reuse,
        "root_cause": _pstr(raw, "root_cause", cap=800),
        "expected_benefit": _pstr(raw, "expected_benefit", cap=600),
        "cost": _pstr(raw, "cost", "effort", cap=200),
        "risks": risks[:6],
        "theme": _pstr(raw, "theme", cap=80),
        # 分析器来源：model / deterministic / deterministic-fallback:<因>。
        # 深度对比与保底评估的产出质量不同，检查者必须能区分。
        "analyzer": _pstr(raw, "analyzer", cap=80),
        # Finding 形状字段保真：manager 的 Finding.to_dict() 经这里入队，
        # 以前 alternatives/touched_paths/new_dimensions/producer_model/
        # extra_proposals/streams 全被丢掉，检查者看不到备选与影响面，
        # 立项审查也排除不了生产者家族。
        "alternatives": _proposal_ls(raw, "alternatives"),
        "touched_paths": _proposal_ls(raw, "touched_paths", cap=16, width=300),
        "new_dimensions": _proposal_ls(raw, "new_dimensions"),
        "producer_model": _pstr(raw, "producer_model", cap=120),
        "created_at": _pstr(raw, "created_at", cap=32),
        "effort": _pstr(raw, "effort", cap=32),
        "extra_proposals": _proposal_dicts(raw, "extra_proposals", 2),
        "streams": _proposal_dicts(raw, "streams", 8),
        # 已消费标记保真：重归一化一条已用过的提议不能把它复活成未用。
        "used_at": _pstr(raw, "used_at", cap=32),
        # 谱系：变体提案指向父提案 + 写清改了什么。没有谱系的
        # "改进版"与原提案在新颖度检查下同罪，系统学不到哪条
        # 谱系在进步（DGM archive 父代选择的确定性版）。
        "parent_id": _pstr(raw, "parent_id", cap=80),
        "variant_note": _pstr(raw, "variant_note", cap=400),
    }


def normalize_proposal(raw: dict, *, origin_kind: str, author: str) -> dict | None:
    """把任意来源的提议收成统一结构；缺 problem/proposal 返回 None。

    外部提议必须带 sources（来源标注是硬要求：没有出处的"外部学习"
    是伪造）；reuse_mode 只认 adopt/adapt/reject，非法值降为 adapt
    并在 risks 里标注——不静默改义。
    """
    if not isinstance(raw, dict):
        return None
    problem = str(raw.get("problem") or "").strip()
    proposal = str(raw.get("proposal") or "").strip()
    if not problem or not proposal:
        return None
    if origin_kind not in ORIGIN_KINDS:
        return None
    sources = _proposal_sources(raw)
    if origin_kind == "external" and not sources:
        return None  # 外部提议无来源 = 不可核对，拒绝入库
    risks = _proposal_ls(raw, "risks")
    reuse, reuse_note = _proposal_reuse(raw, origin_kind)
    if reuse_note:
        risks.append(reuse_note)
    out = _build_proposal_dict(
        raw, problem=problem, proposal=proposal, origin_kind=origin_kind,
        author=author, sources=sources, reuse=reuse, risks=risks)
    # 完整性显式标注：缺 evidence/risks/alternatives/touched_paths/
    # expected_benefit 的提案不拒绝，但检查者/评分必须看得出缺了什么，
    # 不能把"没填"读成"查过且没有"。
    out["completeness"] = proposal_completeness(out)
    # 实验契约清洗：自报指标不在注册表（无法自动复测）→ 丢弃
    # 契约本身而非整条提案，评分侧按无实验处理；baseline 在
    # 立项派生时以实测回填，这里不采信自报基线。
    from agent_stack.flow.evolution_experiment import (
        normalize_experiment)
    exp = normalize_experiment(raw.get("experiment"))
    if exp is not None:
        exp.pop("baseline", None)
        out["experiment"] = exp
    return out


def _proposal_id(origin_kind: str, problem: str) -> str:
    h = hashlib.sha256(f"{origin_kind}:{problem}".encode()).hexdigest()[:10]
    return f"{origin_kind[:3]}-{h}"


def enqueue(existing: list[dict], new: list[dict]) -> tuple[list[dict], list[dict]]:
    """新颖度去重后入队。返回 (全队列, 本批新增)。"""
    have = [str(p.get("problem") or "") for p in existing or []]
    added = []
    for p in new or []:
        if novelty(p["problem"], have)["novel"]:
            added.append(p)
            have.append(p["problem"])
    return list(existing or []) + added, added


# ── 探索者：能力缺口 → 研究任务 ─────────────────────────────
#: 自身能力面清单：每项 = (theme, 缺口描述, 检索词, 与自身现状的对比基线)。
#: 探索者不是漫无目的上网：先有"自己缺什么"，再去外面找谁做得好。
CAPABILITY_GAPS = (
    ("multi-agent-orchestration", "递归委派/调度经济学是否落后于现役框架",
     "recursive multi-agent orchestration delegation",
     "自研 Quad Unit 树 + 委派经济学闸门"),
    ("verification", "checker 独立性与验证强度",
     "LLM agent verification independent checker evaluation",
     "确定性验证 + 跨 family checker + 证据覆盖闸"),
    ("context-memory", "长任务上下文/记忆管理",
     "agent context management memory compression long horizon",
     "三层摄入 + FTS5 工件检索 + 知识库"),
    ("sandbox-security", "agent 沙箱与权限边界",
     "agent sandbox isolation bubblewrap permission",
     "bwrap 默认拒绝最小可见 + 资源限额"),
    ("observability", "可观测性与成本归因",
     "LLM observability tracing opentelemetry gen_ai",
     "attempt 账本 + OTel gen_ai 导出"),
    ("model-supply", "模型供应聚合与路由",
     "LLM gateway routing aggregation litellm",
     "magpie/LiteLLM 预设 + 外部网关探活"),
    ("benchmark", "同预算基准与能力评测",
     "multi-agent benchmark equal budget evaluation",
     "Q1 基准臂骨架（fake 数据，未实测）"),
    ("tool-protocol", "工具协议生态接入",
     "model context protocol MCP tools agent",
     "MCP stdio client + 工具面注入 agent（审计调用）"),
)


def research_tasks(metrics: dict | None = None, *, cursor: int = 0,
                   limit: int = 2,
                   rejected_themes: dict | None = None,
                   track_record: dict | None = None) -> list[dict]:
    """按能力缺口生成结构化研究任务；内部指标差的主题优先。

    metrics 来自管理者内部指标（collect_internal_metrics）：失败模式
    指向哪块，哪块的研究任务排前面——向内发现的问题喂给向外找答案，
    两条线在这里咬合，而不是各跑各的。

    研究记忆也参与排序：某主题被反复 reject（外部方案多次判定
    不值得学）或提案落地率长期垫底，就降权让位给没研究透的主题
    ——探索预算花在边际信息量最高的地方，不是轮换打卡。
    """
    gaps = list(CAPABILITY_GAPS)
    weak = set((metrics or {}).get("weak_themes") or [])
    rejected = rejected_themes or {}
    theme_track = (track_record or {}).get("theme") or {}

    def rank(gap_tuple):
        theme = gap_tuple[0]
        score = 0.0
        if theme in weak:
            score += 2.0
        score -= min(int(rejected.get(theme) or 0), 5) * 0.3
        g = theme_track.get(theme) or {}
        if int(g.get("n") or 0) >= 3 and g.get("rate") is not None:
            score += (float(g["rate"]) - 0.5) * 1.0
        return -score

    start = int(cursor or 0) % len(gaps)
    ordered = gaps[start:] + gaps[:start]
    ordered.sort(key=rank)
    # 对比基线带上内部实况：analyzer 对比的不是静态文案，
    # 是系统现在的真实数字。
    live = ""
    if metrics:
        live = (f"；内部实况 attempts={metrics.get('attempts')} "
                f"失败模式={metrics.get('failure_modes') or []} "
                f"checker分歧={metrics.get('checker_disagreements')} "
                f"tokens/attempt={metrics.get('tokens_per_attempt')}")
    tasks = []
    for theme, gap, query, baseline in ordered[:max(1, int(limit))]:
        tasks.append({
            "theme": theme, "gap": gap, "baseline": baseline + live,
            "question": (f"外部现有项目/论文在「{gap}」上做到了什么？"
                         f"与自身现状（{baseline}）相比，哪些想法/代码"
                         "值得 adopt（直接复用）/ adapt（借鉴改造）/"
                         "reject（明确不学，写清理由）？"),
            "queries": [
                {"kind": "github", "query": query},
                {"kind": "arxiv", "query": query},
                {"kind": "docs", "query": query + " documentation"},
            ],
        })
    return tasks


# ── 探索者：外部源 fetcher（协议化，可注入）─────────────────
class FetchError(RuntimeError):
    """外部源取数失败。调用方必须显式降级，不许伪造。"""


class HttpFetcher:
    """默认 fetcher：GitHub 搜索 API / arXiv API / 文档搜索页。

    协议：``fetch(kind, query) -> list[doc]``，doc =
    {kind,url,title,summary,fetched_at}。限速：两次请求最小间隔；
    缓存：cache_dir 下按 (kind,query) 哈希落盘，TTL 内不重复上网。
    任何网络失败抛 FetchError，由管线转成明确降级。
    """

    def __init__(self, *, cache_dir: Path | str | None = None,
                 min_interval_s: float = 2.0, cache_ttl_s: int = 86400,
                 timeout_s: float = 15.0, opener=None, clock=time.time,
                 sleeper=time.sleep):
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.min_interval_s = float(min_interval_s)
        self.cache_ttl_s = int(cache_ttl_s)
        self.timeout_s = float(timeout_s)
        self._opener = opener or urllib.request.urlopen
        self._clock = clock
        self._sleep = sleeper
        self._last_at = 0.0
        self.fetches = 0
        self.cache_hits = 0

    def _cache_path(self, kind: str, query: str) -> Path | None:
        if not self.cache_dir:
            return None
        h = hashlib.sha256(f"{kind}:{query}".encode()).hexdigest()[:24]
        return self.cache_dir / f"{kind}-{h}.json"

    def fetch(self, kind: str, query: str) -> list[dict]:
        cp = self._cache_path(kind, query)
        if cp and cp.exists():
            try:
                d = json.loads(cp.read_text(encoding="utf-8"))
                if self._clock() - float(d.get("at") or 0) < self.cache_ttl_s:
                    self.cache_hits += 1
                    return list(d.get("docs") or [])
            except (OSError, ValueError):  # noqa: swallow（缓存坏了就重取，不当证据）
                pass
        wait = self.min_interval_s - (self._clock() - self._last_at)
        if self._last_at and wait > 0:
            self._sleep(wait)
        url = self._url(kind, query)
        req = urllib.request.Request(
            url, headers={"User-Agent": "agent-stack-explorer",
                          "Accept": "application/json"})
        try:
            with self._opener(req, timeout=self.timeout_s) as resp:
                body = resp.read().decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001
            raise FetchError(f"{kind} 取数失败：{type(exc).__name__}: {exc}") from exc
        self._last_at = self._clock()
        self.fetches += 1
        docs = self._parse(kind, body)
        if cp:
            try:
                cp.parent.mkdir(parents=True, exist_ok=True)
                cp.write_text(json.dumps(
                    {"at": self._clock(), "docs": docs}, ensure_ascii=False),
                    encoding="utf-8")
            except OSError:  # noqa: swallow（缓存写不进不影响本轮证据）
                pass
        return docs

    def fetch_deep(self, doc: dict, *, max_chars: int = 4000) -> dict:
        """深挖一篇文档：GitHub 取 README，docs 取正文摘录。

        搜索摘要只有一句话描述，靠它判断 adopt/adapt 是猜。
        深挖失败抛 FetchError，调用方保留浅摘要并标注——
        深挖是增强证据，不是新的一票否决。
        """
        kind = str(doc.get("kind") or "")
        url = str(doc.get("url") or "")
        if kind == "github" and doc.get("title"):
            api = (f"https://api.github.com/repos/{doc['title']}/readme")
            headers = {"User-Agent": "agent-stack-explorer",
                       "Accept": "application/vnd.github.raw+json"}
        elif kind == "docs" and url.startswith("http"):
            api, headers = url, {"User-Agent": "agent-stack-explorer"}
        else:
            return doc
        wait = self.min_interval_s - (self._clock() - self._last_at)
        if self._last_at and wait > 0:
            self._sleep(wait)
        req = urllib.request.Request(api, headers=headers)
        try:
            with self._opener(req, timeout=self.timeout_s) as resp:
                body = resp.read(200_000).decode("utf-8", "replace")
        except Exception as exc:  # noqa: BLE001
            raise FetchError(
                f"深挖失败 {url}：{type(exc).__name__}: {exc}") from exc
        self._last_at = self._clock()
        self.fetches += 1
        if kind == "docs":
            body = re.sub(r"<script.*?</script>|<style.*?</style>", " ",
                          body, flags=re.S | re.I)
            body = re.sub(r"<[^>]+>", " ", body)
            body = re.sub(r"\s+", " ", body)
        excerpt = body.strip()[:max_chars]
        if not excerpt:
            return doc
        return {**doc, "deep": True,
                "summary": (str(doc.get("summary") or "")[:400]
                            + f"\n[深挖摘录] {excerpt}")[:max_chars + 500]}

    @staticmethod
    def _url(kind: str, query: str) -> str:
        q = urllib.parse.quote(query)
        if kind == "github":
            # 按 stars 排而不是 updated：最近更新的无名 repo 不是
            # 值得学习的证据，社区验证过的成熟项目才是。
            return (f"https://api.github.com/search/repositories"
                    f"?q={q}&sort=stars&order=desc&per_page=5")
        if kind == "arxiv":
            return (f"https://export.arxiv.org/api/query?search_query=all:{q}"
                    "&sortBy=submittedDate&max_results=5")
        return f"https://duckduckgo.com/html/?q={q}"

    def _parse(self, kind: str, body: str) -> list[dict]:
        at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        docs: list[dict] = []
        if kind == "github":
            try:
                items = json.loads(body).get("items") or []
            except ValueError as exc:
                raise FetchError(f"github 返回非 JSON：{exc}") from exc
            for it in items[:5]:
                docs.append({
                    "kind": "github", "url": str(it.get("html_url") or ""),
                    "title": str(it.get("full_name") or ""),
                    "summary": (str(it.get("description") or "")[:400]
                                + f" stars={it.get('stargazers_count')} "
                                f"license={(it.get('license') or {}).get('spdx_id')} "
                                f"updated={it.get('updated_at')}"),
                    "stars": it.get("stargazers_count"),
                    "license": (it.get("license") or {}).get("spdx_id"),
                    "pushed_at": str(it.get("pushed_at") or ""),
                    "archived": bool(it.get("archived")),
                    "fetched_at": at})
        elif kind == "arxiv":
            for m in re.finditer(
                    r"<entry>.*?<id>(.*?)</id>.*?<title>(.*?)</title>"
                    r".*?<summary>(.*?)</summary>", body, re.S):
                docs.append({
                    "kind": "arxiv", "url": m.group(1).strip(),
                    "title": re.sub(r"\s+", " ", m.group(2)).strip()[:200],
                    "summary": re.sub(r"\s+", " ", m.group(3)).strip()[:400],
                    "fetched_at": at})
        else:
            for m in re.finditer(
                    r'class="result__a" href="([^"]+)"[^>]*>(.*?)</a>',
                    body):
                docs.append({
                    "kind": "docs",
                    "url": urllib.parse.unquote(m.group(1))[:600],
                    "title": re.sub(r"<[^>]+>", "", m.group(2)).strip()[:200],
                    "summary": "", "fetched_at": at})
                if len(docs) >= 5:
                    break
        return [d for d in docs if d["url"]]


def _doc_license(d: dict) -> str:
    return str(d.get("license") or "")


def _doc_blockers(d: dict, license_id: str) -> list[str]:
    """外部方案不能直接借鉴的硬信号（许可证/归档/无摘要）。"""
    blockers = []
    if d.get("kind") == "github" and license_id in ("", "None",
                                                    "NOASSERTION"):
        blockers.append("许可证不清晰")
    if d.get("archived"):
        blockers.append("仓库已归档")
    if not str(d.get("summary") or "").strip():
        blockers.append("无摘要证据")
    return blockers


def _doc_evidence(d: dict, cover: float, blockers: list[str],
                  license_id: str) -> list[str]:
    """单条文档的证据行：来源、覆盖率、阻断项、stars/license、摘要。"""
    return [
        f"{d['kind']} {d['url']}",
        f"相关性覆盖率 {cover:.2f}"
        + (f"；阻断项：{'、'.join(blockers)}" if blockers else "")
        + (f"；stars={d.get('stars')} license={license_id}"
           if d.get("kind") == "github" else "")
        + f"；摘要：{d.get('summary', '')[:200]}",
    ]


def _default_analyzer_proposal(task: dict, d: dict, cover: float,
                               blockers: list[str], license_id: str,
                               mode: str, verb: str) -> dict:
    """把单条外部文档的相关性判定组装成 proposal 结构。"""
    title_or_url = d['title'] or d['url']
    return {
        "problem": f"能力缺口「{task['gap']}」：外部方案 {title_or_url} "
                   f"与自身现状（{task['baseline']}）的差距未评估",
        "proposal": f"{verb} {title_or_url} 的做法：先核对许可证/"
                    "维护活跃度/依赖，再决定替换或增强自身哪一块；"
                    "落地前过 discovery 检查者与同预算验证",
        "evidence": _doc_evidence(d, cover, blockers, license_id),
        "sources": [d],
        "diff_vs_self": f"自身：{task['baseline']}；外部："
                        f"{d.get('summary', '')[:240]}",
        "reuse_mode": mode,
        "expected_benefit": "补齐该能力缺口（量化需落地后同预算对比）",
        "cost": "small" if mode == "reject" else "medium",
        "risks": ["外部方案与 stdlib-only/不锁死原则冲突时必须 reject",
                  "许可证不清晰不得 adopt"],
        "theme": task["theme"],
        "analyzer": "deterministic",
    }


def _default_analyzer(task: dict, docs: list[dict]) -> list[dict]:
    """确定性对比分析：相关性打分 → adopt/adapt/reject 提议。

    这是管线的保底分析器（无模型时也能产出结构化、可核对的提议）；
    生产可注入模型 analyzer 做深度对比，接口相同。相关性 = 查询词
    在标题/摘要中的覆盖率；高覆盖且有许可证/活跃信号 → adapt
    （借鉴改造，默认不直接 adopt 外部代码进核心）；低覆盖 → reject
    并写明理由（明确不学也是产出，避免下轮重复查）。
    """
    words = {w for w in re.split(r"[^a-z0-9]+", task["queries"][0]["query"].lower())
             if len(w) > 2}
    out = []
    for d in docs:
        text = f"{d.get('title', '')} {d.get('summary', '')}".lower()
        cover = (sum(1 for w in words if w in text) / len(words)) if words else 0
        # 结构化信号参与判定：无许可证/已归档/无摘要的外部方案，
        # 相关性再高也不 adapt——借鉴的前提是能合法且持续地用。
        license_id = _doc_license(d)
        blockers = _doc_blockers(d, license_id)
        if cover >= 0.34 and not blockers:
            mode, verb = "adapt", "借鉴改造"
        else:
            mode, verb = "reject", "明确不学"
        out.append(_default_analyzer_proposal(
            task, d, cover, blockers, license_id, mode, verb))
    return out


# ── 探索者：模型深度对比 analyzer（执行壳会话，有界 + 降级）──
_ANALYZER_SCHEMA = """只输出一个 JSON 数组（不要解释文字），每项：
{"problem": "能力缺口与外部方案的差距（具体）",
 "proposal": "adopt/adapt/reject 后具体做什么",
 "reuse_mode": "adopt|adapt|reject",
 "diff_vs_self": "外部方案与自身现状的实质差异",
 "evidence": ["引用文档编号与关键事实，如 [1] 许可证 MIT、活跃维护"],
 "source_indexes": [1],
 "expected_benefit": "预期收益（尽量量化）",
 "cost": "small|medium|large",
 "risks": ["许可证/依赖/锁死/维护风险"],
 "experiment": {"hypothesis": "可证伪假设：落地后哪个指标应如何变",
   "metric": "success_rate|tokens_per_attempt|checker_disagreement_rate|failure_mode_rate",
   "window_days": 7}}
铁律：
- experiment.metric 只能从上面四个可自动复测指标里选；落地后
  系统会按观察窗实测判定是否兑现，选错指标等于自证失败。
- 只能引用下面给出的文档（source_indexes 填编号）；编造来源 = 整条作废。
- adopt 只给许可证清晰、维护活跃、且不破坏 stdlib-only/不锁死原则的方案；
  拿不准就 adapt（借鉴想法自己实现）或 reject（写清不学理由）。
- 最多 4 条；没有值得学的就输出 []，不要凑数。"""


def _analyzer_prompt(task: dict, docs: list[dict], max_chars: int) -> str:
    lines = [
        "你是探索者：拿外部资料与自身系统对比，判断什么值得学习复用。",
        f"# 能力缺口\n{task['gap']}",
        f"# 自身现状（对比基线）\n{task['baseline']}",
        f"# 问题\n{task['question']}",
        "# 外部文档（只能引用这些）",
    ]
    for i, d in enumerate(docs, 1):
        # 深挖摘录拼在 summary 400 字之后：固定截 400 等于
        # 深挖预算白花、模型只看到一句话摘要。deep 文档放宽。
        cap = 2400 if d.get("deep") else 400
        lines.append(f"[{i}] ({d.get('kind')}) {d.get('title') or ''}\n"
                     f"    {d.get('url')}\n"
                     f"    {str(d.get('summary') or '')[:cap]}")
    lines.append(f"# 输出\n{_ANALYZER_SCHEMA}")
    return "\n\n".join(lines)[:max_chars]


def _parse_analyzer_output(text: str) -> list[dict] | None:
    """模型输出 → 提议 dict 列表。解析不了返回 None（调用方降级）。"""
    s = (text or "").strip()
    m = re.search(r"```(?:json)?\s*(.+?)```", s, re.S)
    if m:
        s = m.group(1).strip()
    i, j = s.find("["), s.rfind("]")
    if not (0 <= i < j):
        # 容忍 {"proposals": [...]} 形状
        i, j = s.find("{"), s.rfind("}")
        if not (0 <= i < j):
            return None
    try:
        obj = json.loads(s[i:j + 1])
    except ValueError:  # noqa: swallow（模型输出坏 JSON=降级信号，调用方走确定性评估）
        return None
    if isinstance(obj, dict):
        obj = obj.get("proposals")
    if not isinstance(obj, list):
        return None
    return [x for x in obj if isinstance(x, dict)]


def _default_model_runner(prompt: str, *, timeout_s: int) -> str:
    """经执行壳起一次 explorer 会话（任意 agent/API，壳决定谁跑）。

    会话失败/停止/暂缓一律抛 RuntimeError，由 analyzer 转降级——
    模型层不可用不是探索者停摆的理由，确定性评估还能产出提议。
    """
    from agent_stack.agents import session as S
    from agent_stack.runtime.paths import stack_root
    # 无 agent 预检：没有可用后端就立刻降级确定性评估，
    # 不起一个注定超时/失败的会话空烧时间。
    try:
        from agent_stack.agents.shell import backend_status
        backend = backend_status("explorer")
        if not backend.get("ok"):
            raise RuntimeError(f"无可用 agent 后端：{backend.get('why')}")
    except RuntimeError:
        raise
    except Exception:  # noqa: BLE001  # noqa: swallow（预检失败不挡原路径）
        pass
    res = S.run("explorer", prompt, stack_root(), session=None,
                timeout=timeout_s)
    if res.stopped or res.deferred or res.rc != 0 or not (res.out or "").strip():
        raise RuntimeError(
            f"模型会话不可用 rc={res.rc} {res.error or ''}".strip())
    return res.out


def _picked_sources(item: dict, bounded: list[dict]) -> list[dict]:
    """把模型给的来源编号解析成实际文档（越界/非数字编号跳过）。"""
    idx = item.get("source_indexes") or item.get("sources") or []
    picked = []
    for x in idx if isinstance(idx, list) else [idx]:
        try:
            n = int(x)
        except (TypeError, ValueError):  # noqa: swallow（非编号引用不算证据，跳过该引用）
            continue
        if 1 <= n <= len(bounded):
            picked.append(bounded[n - 1])
    return picked


def _model_evidence(item: dict, picked: list[dict]) -> list:
    """模型显式 evidence 优先；为空时回退到引用文档的 kind/url。"""
    evidence = [str(e) for e in (item.get("evidence") or [])][:6]
    if evidence:
        return evidence
    return [f"{d['kind']} {d['url']}" for d in picked]


def _model_item_proposal(item: dict, bounded: list[dict], task: dict):
    """校验单条模型提议：来源编号必须落在实际文档内，reuse_mode 必须合法。

    不可核对来源或没有明确复用判定时返回 None（整条丢弃，不修补）。
    """
    picked = _picked_sources(item, bounded)
    if not picked:
        return None  # 无可核对来源 = 伪造风险，整条丢弃不修补
    mode = str(item.get("reuse_mode") or "").strip().lower()
    if mode not in REUSE_MODES:
        return None  # 模型没给出明确复用判定，不替它猜
    return {
        "problem": _pstr(item, "problem"),
        "proposal": _pstr(item, "proposal"),
        "evidence": _model_evidence(item, picked),
        "sources": picked,
        "diff_vs_self": _pstr(item, "diff_vs_self"),
        "reuse_mode": mode,
        "expected_benefit": _pstr(item, "expected_benefit"),
        "cost": _pstr(item, "cost") or "medium",
        "risks": [str(r) for r in (item.get("risks") or [])][:6],
        "theme": task["theme"],
        "analyzer": "model",
    }


def _deterministic_fallback(task: dict, bounded: list[dict], analyze,
                            mode: str, log, exc=None) -> list[dict]:
    """模型分析失败/来源全被丢弃时的确定性降级，并把原因标注进提议。"""
    analyze.fallbacks += 1
    analyze.mode = mode
    if exc is None:
        log("  ! 探索者模型提议全无可核对来源，降级确定性评估")
    else:
        log(f"  ! 探索者模型对比降级：{exc}")
    out = _default_analyzer(task, bounded)
    for p in out:
        p["analyzer"] = analyze.mode
        if exc is not None:
            p.setdefault("risks", []).append(
                f"模型深度对比不可用（{exc}），本条为确定性相关性评估")
    return out


def make_model_analyzer(*, runner=None, max_docs: int = 8,
                        max_chars: int = 12000, timeout_s: int = 600,
                        max_proposals: int = 4, log=None):
    """深度对比 analyzer：模型会话优先，确定性评估降级。

    预算有界：每研究任务至多一次模型会话（``runner(prompt)->str``，
    可注入供测试）、至多 ``max_docs`` 篇文档、提示词 ``max_chars``
    字符、至多 ``max_proposals`` 条提议。防伪造：提议引用的
    ``source_indexes`` 必须落在实际取到的文档内，越界/无引用整条
    丢弃；sources 由管线按编号回填真实文档，模型写什么 URL 都不算。
    返回的 callable 带 ``mode``/``calls``/``fallbacks`` 属性供留痕。
    """
    log = log or (lambda m: None)
    run = runner or (lambda p: _default_model_runner(p, timeout_s=timeout_s))

    def analyze(task: dict, docs: list[dict]) -> list[dict]:
        bounded = list(docs or [])[:max(1, int(max_docs))]
        if not bounded:
            analyze.mode = "deterministic"
            return _default_analyzer(task, bounded)
        analyze.calls += 1
        try:
            raw_items = _parse_analyzer_output(
                run(_analyzer_prompt(task, bounded, int(max_chars))))
            if raw_items is None:
                raise RuntimeError("模型输出不是 JSON 数组")
        except Exception as exc:  # noqa: BLE001  # noqa: swallow（降级是设计路径，原因标注进提议不静默）
            return _deterministic_fallback(
                task, bounded, analyze,
                f"deterministic-fallback:{type(exc).__name__}", log, exc=exc)
        out = []
        for item in raw_items[:max(1, int(max_proposals))]:
            proposal = _model_item_proposal(item, bounded, task)
            if proposal is not None:
                out.append(proposal)
        if not out and raw_items:
            # 模型给了东西但全被防伪造闸丢掉：这是信号不是空结果，
            # 降级产出并标注，不让一轮研究白跑也不放行伪造。
            return _deterministic_fallback(
                task, bounded, analyze,
                "deterministic-fallback:unverifiable-sources", log)
        analyze.mode = "model"
        return out

    analyze.mode = "model"
    analyze.calls = 0
    analyze.fallbacks = 0
    return analyze


def _fetch_task_queries(task: dict, fetcher, budget: int, used: int,
                        errors: list[str], log) -> tuple[list[dict], int]:
    """单任务的查询取数；配额用尽/取数异常都记进 errors，不连坐后续任务。"""
    docs: list[dict] = []
    for q in task["queries"]:
        if used >= max(0, int(budget)):
            errors.append(f"fetch 配额用尽（{budget}），跳过 {q['kind']}")
            continue
        used += 1
        try:
            docs += fetcher.fetch(q["kind"], q["query"])
        except FetchError as exc:
            errors.append(str(exc))
            log(f"  ! 探索者取数降级：{exc}")
    return docs, used


def _dedup_task_docs(docs: list[dict], seen: set) -> tuple[list[dict], int]:
    """按 URL 去重；已研究过的来源计入 skipped，新来源登记进 seen。"""
    fresh = []
    skipped = 0
    for d in docs:
        if str(d.get("url") or "") in seen:
            skipped += 1
        else:
            fresh.append(d)
            seen.add(str(d.get("url") or ""))
    return fresh, skipped


def _deep_enrich_docs(docs: list[dict], fetcher, deep_budget: int,
                     deep_used: int, errors: list[str], log
                     ) -> tuple[list[dict], int]:
    """对 github/docs 类来源在深挖预算内补正文；失败保留浅摘要。"""
    fetch_deep = getattr(fetcher, "fetch_deep", None)
    if not (fetch_deep and deep_budget > 0):
        return docs, deep_used
    enriched = []
    for d in docs:
        if deep_used < deep_budget and d.get("kind") in (
                "github", "docs"):
            deep_used += 1
            try:
                d = fetch_deep(d)
            except FetchError as exc:
                errors.append(str(exc))
                log(f"  ! 探索者深挖降级（保留浅摘要）：{exc}")
        enriched.append(d)
    return enriched, deep_used


def explorer_research(*, metrics: dict | None = None, cursor: int = 0,
                      fetcher=None, analyzer=None, fetch_budget: int = 6,
                      cache_dir: Path | str | None = None,
                      seen_urls: set | None = None,
                      rejected_themes: dict | None = None,
                      track_record: dict | None = None,
                      deep_budget: int = 3,
                      log=None) -> dict:
    """探索者一轮外部研究。返回 {proposals, degraded, tasks, fetches...}。

    fetch_budget 是本轮上网配额（高强度但有界）；超配额的查询跳过并
    标注。全部源失败 → degraded=True、proposals=[]，不伪造。

    研究记忆（seen_urls，来自进化账本）：已研究过的来源不再重复
    分析——探索的边际价值在新证据，重复查同一批 repo 是空烧。
    深挖（deep_budget）：对最相关的几篇取 README/正文摘录，
    analyzer 看到的不只是搜索摘要一句话。
    """
    log = log or (lambda m: None)
    fetcher = fetcher or HttpFetcher(cache_dir=cache_dir)
    analyzer = analyzer or _default_analyzer
    tasks = research_tasks(metrics, cursor=cursor,
                           rejected_themes=rejected_themes,
                           track_record=track_record)
    proposals: list[dict] = []
    errors: list[str] = []
    used = 0
    seen = set(seen_urls or set())
    skipped_seen = 0
    deep_used = 0
    for task in tasks:
        docs, used = _fetch_task_queries(
            task, fetcher, fetch_budget, used, errors, log)
        docs, skipped = _dedup_task_docs(docs, seen)
        skipped_seen += skipped
        if not docs:
            continue
        docs, deep_used = _deep_enrich_docs(
            docs, fetcher, deep_budget, deep_used, errors, log)
        for raw in analyzer(task, docs):
            p = normalize_proposal(raw, origin_kind="external",
                                   author="explorer")
            if p:
                proposals.append(p)
    degraded = not proposals and bool(errors)
    return {"proposals": proposals, "degraded": degraded,
            "errors": errors, "tasks": tasks, "fetches": used,
            "skipped_seen": skipped_seen, "deep_fetches": deep_used,
            "analyzer_mode": str(getattr(analyzer, "mode", "deterministic")),
            "analyzer_calls": int(getattr(analyzer, "calls", 0) or 0),
            "analyzer_fallbacks": int(getattr(analyzer, "fallbacks", 0) or 0),
            "next_cursor": int(cursor or 0) + len(tasks)}


# ── 管理者：内部指标 → 内部提议 ─────────────────────────────
def _metric_failures(rows: list) -> Counter:
    failures = Counter(str(r.get("defect_fingerprint") or r.get("gate") or "")
                       for r in rows
                       if str(r.get("verdict") or "").lower() not in
                       {"pass", "accept", ""} or r.get("verify_ok") is False)
    failures.pop("", None)
    return failures


def _metric_disagreements(rows: list) -> list:
    # checker 分歧：verify_ok 与 verdict 不一致，或低置信 pass
    return [r for r in rows
            if (r.get("verify_ok") is True
                and str(r.get("verdict") or "").lower() in {"fail", "reject"})
            or (r.get("verify_ok") is False
                and str(r.get("verdict") or "").lower() in {"pass", "accept"})
            or (isinstance(r.get("confidence"), (int, float))
                and float(r["confidence"]) < 0.5
                and str(r.get("verdict") or "").lower() in {"pass", "accept"})]


def _metric_window(ws: list) -> dict:
    judged = [r for r in ws if str(r.get("verdict") or "").lower()
              in ("pass", "rework", "fail")]
    n = len(judged)
    toks = sum(int(r.get("tokens_in") or 0)
               + int(r.get("tokens_out") or 0) for r in ws)
    return {"attempts": len(ws), "judged": n,
            "success_rate": (round(sum(
                1 for r in judged
                if str(r["verdict"]).lower() == "pass") / n, 3)
                if n else None),
            "tokens_per_attempt": (toks // len(ws)) if ws else None}


def _metric_weak_themes(failures: Counter, stall: dict, tokens: int,
                        rows: list) -> list:
    weak = []
    if failures:
        weak.append("verification")
    if stall.get("stall"):
        weak.append("multi-agent-orchestration")
    if tokens and rows and tokens / max(1, len(rows)) > 20000:
        weak.append("context-memory")
    return weak


def _read_all_attempts(store, topics) -> list:
    """逐 topic 读 attempt 账本；单个 topic 账坏不拖全表。"""
    rows: list[dict] = []
    for t in topics:
        try:
            rows += read_attempts(store.dir(t.name))
        except Exception:  # noqa: BLE001  # noqa: swallow（单 topic 账坏不拖全表）
            continue
    return rows


def _tokens_total(rows: list[dict]) -> int:
    return sum(int(r.get("tokens_in") or 0) + int(r.get("tokens_out") or 0)
               for r in rows)


def _stall_assessment(rows: list[dict]):
    """把 attempt 行映射成 stall 评估所需的 outcome/tokens 形状。"""
    return assess([{
        **r,
        "outcome": ("pass" if r.get("verify_ok") else "fail"),
        "tokens": int(r.get("tokens_in") or 0)
        + int(r.get("tokens_out") or 0),
    } for r in rows])


def _window_rows(rows: list[dict], now_ts: float, recent: bool) -> list:
    """近 7 天（recent=True）或更早的历史窗口（recent=False）。

    只统计有合法 ts 的行；窗口边界与原内联比较完全一致。
    """
    cutoff = now_ts - 7 * 86400
    if recent:
        return [r for r in rows if float(r.get("ts") or 0) > cutoff]
    return [r for r in rows
            if 0 < float(r.get("ts") or 0) <= cutoff]


def collect_internal_metrics(store, *, stack_root: Path | str | None = None) -> dict:
    """读自身账本与代码，产出可核对的内部指标（不是模型自述）。"""
    try:
        topics = store.list()
    except Exception:  # noqa: BLE001  # noqa: swallow（账本读不到=指标为空，不伪造）
        topics = []
    rows = _read_all_attempts(store, topics)
    summary = summarize(rows)
    failures = _metric_failures(rows)
    disagree = _metric_disagreements(rows)
    tokens = _tokens_total(rows)
    stall = _stall_assessment(rows)
    phases = Counter(str(getattr(t, "phase", "") or "") for t in topics)
    code = _code_signals(Path(stack_root)) if stack_root else {}
    weak = _metric_weak_themes(failures, stall, tokens, rows)
    # 时间窗趋势：全历史指标会让三个月前的失败永远触发同一提案。
    # 近 7 天 vs 此前（有 ts 的行）分开算，管理者看的是"在变好
    # 还是变坏"，不是一本永远只增不减的旧账。
    now_ts = time.time()
    recent = _window_rows(rows, now_ts, True)
    prior = _window_rows(rows, now_ts, False)
    return {
        "attempts": len(rows), "summary": summary,
        "failure_modes": failures.most_common(5),
        "checker_disagreements": len(disagree),
        "tokens_total": tokens,
        "tokens_per_attempt": (tokens // len(rows)) if rows else None,
        "stall": stall, "topic_phases": dict(phases),
        "code": code, "weak_themes": weak,
        "window_recent": _metric_window(recent),
        "window_prior": _metric_window(prior),
    }

def _code_signals(root: Path) -> dict:
    src = root / "src" / "agent_stack"
    files: list[tuple[int, str]] = []
    long_funcs = 0
    total = 0
    try:
        paths = list(src.rglob("*.py"))
    except OSError:  # noqa: swallow（源码读不到=无代码信号）
        return {}
    for p in paths:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:  # noqa: swallow（单文件读不到跳过）
            continue
        n = text.count("\n") + 1
        total += n
        # 路径统一 posix：同一问题在 Windows/Linux 上必须是同一
        # 身份，否则去重/冷却按分隔符分叉、重复提案。
        files.append((n, p.relative_to(root).as_posix()))
        try:
            tree = ast.parse(text)
        except SyntaxError:  # noqa: swallow（语法坏文件不计复杂度，lint 会报）
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if (node.end_lineno or node.lineno) - node.lineno > 200:
                    long_funcs += 1
    files.sort(reverse=True)
    return {"py_files": len(paths), "lines": total,
            "largest": files[:5], "long_functions": long_funcs}


def _proposal_success_trend(metrics: dict):
    recent = metrics.get("window_recent") or {}
    prior = metrics.get("window_prior") or {}
    if not (recent.get("judged", 0) >= 20 and prior.get("judged", 0) >= 20
            and recent.get("success_rate") is not None
            and prior.get("success_rate") is not None
            and prior["success_rate"] - recent["success_rate"] >= 0.15):
        return None
    return {
        "problem": f"近 7 天成功率 {recent['success_rate']:.0%}，"
                   f"较此前 {prior['success_rate']:.0%} 跌 "
                   f"{prior['success_rate'] - recent['success_rate']:.0%}"
                   "（系统在退化）",
        "proposal": "复盘近窗失败模式与最近落地的自进化变更，"
                    "必要时回滚校准阈值/提案变更",
        "evidence": [f"window_recent={recent}",
                     f"window_prior={prior}"],
        "root_cause": "近期变更（自进化落地/阈值/模型供应）引入退化，"
                      "或任务难度结构变化",
        "expected_benefit": "止住成功率下滑",
        "cost": "medium",
        "risks": ["窗口样本含任务结构差异，需分 gate 核对"],
        "theme": "reliability"}


def _proposal_failure_modes(metrics: dict, n: int) -> list[dict]:
    out = []
    for fp, count in (metrics.get("failure_modes") or [])[:3]:
        if count >= 3:
            out.append({
                "problem": f"失败模式「{fp}」重复出现 {count} 次（attempt 样本 {n}）",
                "proposal": f"针对「{fp}」做根因修复并加负向测试，"
                            "而不是继续靠重试吸收",
                "evidence": [f"attempt 账本 failure_modes: {fp}×{count}",
                             f"样本量 attempts={n}"],
                "root_cause": "同指纹重复 = 结构性问题（闸门/契约/提示词），"
                              "不是模型随机性",
                "expected_benefit": f"消除约 {count} 次同类返工",
                "cost": "medium",
                "risks": ["修错层会把失败转移到别的 gate，需同预算对比"],
                "theme": "verification"})
    return out


def _proposal_checker(metrics: dict, n: int):
    dis = int(metrics.get("checker_disagreements") or 0)
    if not (n >= 10 and dis / n >= 0.1):
        return None
    return {
        "problem": f"checker 分歧率 {dis}/{n}（{dis / n:.0%}）："
                   "verify 与 verdict 不一致或低置信 pass 偏多",
        "proposal": "收紧 checker 证据要求/独立性阈值，并把分歧样本"
                    "做成校准集回归",
        "evidence": [f"checker_disagreements={dis}", f"attempts={n}"],
        "root_cause": "生产/判断分离强度不足或 rubric 不可判定",
        "expected_benefit": "减少假阳性交付与无谓返工",
        "cost": "medium", "risks": ["阈值过严会拖慢 direct 路径"],
        "theme": "verification"}


def _proposal_stall(metrics: dict):
    stall = metrics.get("stall") or {}
    if not stall.get("stall"):
        return None
    return {
        "problem": f"进展停滞信号：{stall.get('reasons')}（窗口 "
                   f"{stall.get('n')}，成功率 {stall.get('success_rate')}）",
        "proposal": "对停滞分支触发 replan/escalate 策略复盘，"
                    "校准委派与调度阈值",
        "evidence": [f"progress assess: {stall}"],
        "root_cause": "拆分/调度经济学参数未被真实数据校准",
        "expected_benefit": "减少预算空烧",
        "cost": "medium", "risks": ["样本窗口小，勿过度调参"],
        "theme": "multi-agent-orchestration"}


def _proposal_token_cost(metrics: dict, n: int):
    tpa = metrics.get("tokens_per_attempt")
    if not (tpa and tpa > 20000 and n >= 10):
        return None
    return {
        "problem": f"平均每 attempt {tpa} tokens（总 "
                   f"{metrics.get('tokens_total')}），上下文成本偏高",
        "proposal": "审计 Tier1 常驻上下文与工件注入，做上下文压缩/"
                    "工具裁剪的同预算对比",
        "evidence": [f"tokens_per_attempt={tpa}", f"attempts={n}"],
        "root_cause": "上下文装配未按价值密度裁剪",
        "expected_benefit": "同等成功率下降低 token 成本",
        "cost": "medium", "risks": ["裁过头伤成功率，需基准守门"],
        "theme": "context-memory"}


def _proposal_largest_module(metrics: dict, previous: dict | None):
    code = metrics.get("code") or {}
    largest = code.get("largest") or []
    prev_largest = ((previous or {}).get("code") or {}).get("largest") or []
    largest_unchanged = bool(
        largest and prev_largest
        and largest[0][1] == prev_largest[0][1]
        and abs(int(largest[0][0]) - int(prev_largest[0][0])) < 200)
    if not (largest and largest[0][0] > 3000 and not largest_unchanged):
        return None
    return {
        "problem": f"最大模块 {largest[0][1]} 已 {largest[0][0]} 行，"
                   f"长函数 {code.get('long_functions')} 个，"
                   "结构清晰度在退化",
        "proposal": "按域拆分最大模块（只搬不改行为，测试先行），"
                    "或明确其为冻结核心并写清边界",
        "evidence": [f"largest={largest[:3]}",
                     f"py_files={code.get('py_files')} lines={code.get('lines')}"],
        "root_cause": "功能持续堆进同一文件，域边界未及时切分",
        "expected_benefit": "降低改动风险与冷启动理解成本",
        "cost": "large", "risks": ["大搬家易引入回归，必须小步+全量测试"],
        "theme": "structure"}


def _proposal_topic_failures(metrics: dict):
    phases = metrics.get("topic_phases") or {}
    bad = sum(int(phases.get(k) or 0) for k in ("failed", "quarantined"))
    total_topics = sum(int(v or 0) for v in phases.values())
    if not (total_topics >= 10 and bad / total_topics >= 0.3):
        return None
    return {
        "problem": f"topic 失败/隔离占比 {bad}/{total_topics}（{bad / total_topics:.0%}）",
        "proposal": "复盘失败 topic 的共同阶段与原因，优先修系统性"
                    "阻塞而不是逐个重试",
        "evidence": [f"topic_phases={phases}"],
        "root_cause": "入口准入或某阶段闸门与真实任务不匹配",
        "expected_benefit": "提高自主线产出率",
        "cost": "medium", "risks": ["样本含历史 topic，需按时间窗复核"],
        "theme": "reliability"}


def internal_proposals(metrics: dict,
                       previous: dict | None = None) -> list[dict]:
    """阈值规则产出内部提议：每条带证据数字与根因假设。

    指标不足（样本太少）时不硬凑——管理者的价值是看见真问题，
    不是每轮必须交作业。previous 是上轮指标快照：趋势提案只在
    "变坏"时触发，静态大文件这类恒真信号在无变化时不再重复提
    （进化账本去重是第二道防线，这里是第一道）。
    """
    n = int(metrics.get("attempts") or 0)
    candidates = [
        _proposal_success_trend(metrics),
        *_proposal_failure_modes(metrics, n),
        _proposal_checker(metrics, n),
        _proposal_stall(metrics),
        _proposal_token_cost(metrics, n),
        _proposal_largest_module(metrics, previous),
        _proposal_topic_failures(metrics),
    ]
    out = [r for r in candidates if r]
    for r in out:
        r.setdefault("analyzer", "deterministic")
    props = [p for p in (normalize_proposal(r, origin_kind="internal",
                                            author="manager") for r in out)
             if p]
    # 管理者提案生来带实验契约：指标就是触发它的那个内部
    # 指标，baseline 是当前实测——落地后观察窗满自动判兑现，
    # 不再靠 expected_benefit 自由文本自说自话。
    from agent_stack.flow.evolution_experiment import derive_experiment
    for p in props:
        exp = derive_experiment(p, metrics)
        if exp is not None:
            p["experiment"] = exp
    return props

__all__ = ["CAPABILITY_GAPS", "FetchError", "HttpFetcher",
           "normalize_proposal", "enqueue", "research_tasks",
           "explorer_research", "make_model_analyzer",
           "collect_internal_metrics", "internal_proposals"]

# ── 系统摘要（管理者看的材料）────────────────────────────────
def _digest_engine() -> str:
    from agent_stack.ops import engine as EN
    try:
        res = EN.resolve()
        hold = EN.holder()
        return (
            "# 推进器\n"
            f"- 该开：{res.get('engine')}（{res.get('why', '')}）\n"
            f"- 租约文件记录（不证明当前持锁）：{hold.get('loop') or '（无可读记录）'}"
            f" pid={hold.get('pid') or '?'} 自 {hold.get('at') or '?'}\n"
            f"- 急停：{'是' if EN.halted().exists() else '否'}")
    except Exception as exc:  # noqa: BLE001
        return f"# 推进器\n- 读不到：{type(exc).__name__}: {exc}"


def _digest_device() -> str:
    # 资源（跨平台：内存/磁盘/负载都走平台适配，Windows 上没有 /proc 也能读）
    try:
        from agent_stack.runtime import platform_resources as PR
        mem = PR.memory_status()
        load = PPROC.loadavg()
        du = shutil.disk_usage(str(home()))
        free_gb = du.free / 1e9
        total_gb = du.total / 1e9
        temp = ""
        for p in Path("/sys/class/thermal").glob("thermal_zone*/temp"):
            try:
                temp = f"{int(p.read_text().strip()) / 1000:.1f}°C"
                break
            except (OSError, ValueError):  # noqa: swallow（温度区有的读得到有的读不到（虚拟化/权限），跳过去拿下一个）
                continue
        mem_text = (f"{mem.avail_mb}MB / {mem.total_mb}MB"
                    if mem.known and mem.total_mb is not None else "未知")
        load_text = ("%.2f %.2f %.2f" % load) if load else "未知"
        return (
            "# 设备\n"
            f"- 内存可用 {mem_text}\n"
            f"- 负载 {load_text}\n"
            f"- 磁盘 {free_gb:.1f}GB 可用 / {total_gb:.1f}GB\n"
            f"- 温度 {temp or '未知'}")
    except Exception as exc:  # noqa: BLE001
        return f"# 设备\n- 读不到：{type(exc).__name__}: {exc}"


def _digest_services() -> str:
    # 服务状态：管理者的职责第一条就是"确认查过服务"，但它只有只读工具，
    # 跑不了服务命令。控制面把结果采集进来，它才能核对"某个服务是不是
    # 真的挂了"，而不是凭感觉报正常/异常。
    # S3b：统一走 agent_stack.ops.services（Linux systemd / macOS launchd /
    # Windows Task Scheduler），不再直调 systemctl；问不到显式 unknown。
    try:
        from agent_stack.ops import services
        from agent_stack.ops.loopd import service_state_text
        units = ["agent-autonomy.service", "agent-dashboard.service",
                 "agent-supervisor.service", "agent-bridge.service"]
        try:
            from agent_stack.ops import engine as _EN
            # 推进器单元名**不写死**：`ops/engine` 是唯一事实源。
            # 写死一份的后果和控制在别处写死一样——换引擎后这里还在看
            # 一个不存在的单元，服务表永远显示 inactive。
            units = list(dict.fromkeys([_EN.ENGINE_UNITS["flow"],
                                        *units, *_EN.LOOP_UNITS]))
        except Exception:  # noqa: BLE001  # noqa: swallow（引擎模块读不到：用固定清单，少几个别名）
            pass

        def _base(u: str) -> str:
            b = str(u or "")
            for pre in ("com.agent-stack.", "AgentStack\\"):
                if b.startswith(pre):
                    b = b[len(pre):]
            return b.removesuffix(".service")

        # 事件触发型单元 inactive 是**正常**：bridge 由消息队列的 path 单元
        # 拉起，一轮处理完就退出。不标注的话，每次体检都会把它报成
        # "服务挂了"，真正的异常反而被这条噪音淹没。
        expect_inactive = {
            "agent-bridge": "事件触发，inactive 正常",
        }
        backend = services.backend_name()
        lines = []
        for u in units:
            try:
                s = service_state_text(services.status(u))
            except Exception:  # noqa: BLE001  # noqa: swallow（单个单元异常=unknown）
                s = "unknown"
            note = ""
            if _base(u) in expect_inactive and s not in ("active", "unknown"):
                note = f"（{expect_inactive[_base(u)]}）"
            lines.append(f"- {u}：{s}{note}")
        return f"# 服务（{backend}）\n" + "\n".join(lines)
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（服务层不可用：明确写读不到，不写"正常"）
        return (f"# 服务\n- 读不到："
                f"{type(exc).__name__}: {exc}")


def _digest_needs_human() -> str:
    # 待人工（授权/外部动作）：管理者需要知道"有没有事在等人"，
    # 否则它会把"人的授权没到"误判成"系统卡住"，或者反过来漏报。
    try:
        nh = life_dir() / "needs-human.jsonl"
        rows: list[dict] = []
        for line in nh.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                d = json.loads(line)
            except ValueError:  # noqa: swallow（单行坏 JSON 跳过：其余待办照常上报）
                continue
            if isinstance(d, dict):
                rows.append(d)
        rows = rows[-5:]
        return "# 待人工（授权/外部动作）\n" + (
            "\n".join(f"- {x.get('topic') or '?'}｜{x.get('kind') or '?'}｜"
                      f"{str(x.get('needs') or x.get('why') or '')[:120]}"
                      for x in rows) if rows else "- 0 条")
    except FileNotFoundError:  # noqa: swallow（没有清单 = 确实没有待人工）
        return "# 待人工（授权/外部动作）\n- 0 条"
    except Exception as exc:  # noqa: BLE001  # noqa: swallow（清单坏了：写读不到，不猜 0 条）
        return (f"# 待人工（授权/外部动作）\n- 读不到："
                f"{type(exc).__name__}: {exc}")


def _digest_topic_row(store: TopicStore, t) -> str:
    ws = store.load_workstreams(t.name)
    quad_note = ""
    if getattr(t, "engine_version", "") == "quad_step_v1":
        # Quad 的进度在 nodes/{unit}/unit.json，不在 workstream.json；
        # 只读旧账本会让管理者看到的所有 Quad topic 都像空壳。
        try:
            from agent_stack.store.quad import QuadStore
            units = [u for u in QuadStore(store, t.name).list()
                     if u.control_state != "retired" and not u.superseded_by]
            done_n = sum(1 for u in units
                         if u.phase == QuadPhase.COMPLETED.value)
            quad_note = f"｜units={len(units)}（完成 {done_n}）"
        except Exception as exc:  # noqa: BLE001（单 topic 账本坏了不拖垮管理者摘要）
            quad_note = f"｜units 读不到：{type(exc).__name__}"
    return (f"- {t.name}｜{t.phase}｜P{t.priority}｜{t.tag.origin}｜"
            f"rounds={json.dumps(t.rounds, ensure_ascii=False)}"
            + quad_note
            + (f"｜{t.closed_reason[:60]}" if t.closed_reason else "")
            + (f"｜failed_at={t.failed_at_phase}" if t.failed_at_phase else "")
            + (f"｜ws={len(ws)}（成功 {sum(1 for w in ws if w.ok)}）"
               if ws else ""))


def _digest_topic_sections(store: TopicStore, topics: list) -> list[str]:
    # topic 账本：异常优先，其次在飞，最后最近收尾的几条。
    # 以前这里 `store.list()` 排序后取 `rows[-20:]`，取到的是**目录名字典序
    # 最后 20 个**，不是最近 20 个——管理者看到的可能是一批早已结束的旧 topic，
    # 真正的失败/隔离反而被挤掉。
    odd = [t for t in topics
           if t.phase in (TopicPhase.FAILED.value,
                          TopicPhase.QUARANTINED.value,
                          TopicPhase.PAUSED.value)]
    live = [t for t in topics
            if t.phase not in (TopicPhase.CLOSED.value,
                               TopicPhase.FAILED.value,
                               TopicPhase.QUARANTINED.value,
                               TopicPhase.PAUSED.value)]
    done = sorted([t for t in topics if t.phase == TopicPhase.CLOSED.value],
                  key=lambda t: (t.updated_at or "", t.name), reverse=True)[:8]
    sections: list[str] = []
    if odd:
        sections.append("# 异常 topic（优先核对：失败/隔离/暂停）\n"
                        + "\n".join(_digest_topic_row(store, t) for t in odd[:10]))
    if live:
        sections.append("# 在飞 topic\n"
                        + "\n".join(_digest_topic_row(store, t) for t in live[:12]))
    if done:
        sections.append("# 最近收尾的 topic\n"
                        + "\n".join(_digest_topic_row(store, t) for t in done))
    return sections


def _digest_events(store: TopicStore, topics: list) -> str:
    # 最近事件：按更新时间取最近 6 个 topic，而不是目录名字典序的最后 6 个。
    evs: list[str] = []
    recent_topics = sorted(topics, key=lambda t: (t.updated_at or "", t.name),
                           reverse=True)[:6]
    for t in recent_topics:
        p = store.dir(t.name) / "events.jsonl"
        try:
            tail = p.read_text(encoding="utf-8").splitlines()[-4:]
        except OSError:  # noqa: swallow（这个 topic 还没产生事件文件，没有就是没有）
            continue
        for ln in tail:
            try:
                e = json.loads(ln)
            except ValueError:  # noqa: swallow（坏行跳过——同一文件里其他事件照样进摘要）
                continue
            evs.append(f"- {e.get('ts')} {t.name} {e.get('event')}"
                       f" {str({k: v for k, v in e.items() if k not in ('ts', 'event')})[:100]}")
    return "# 最近事件\n" + ("\n".join(evs[-16:]) or "（无）")



def _digest_module_sizes() -> str:
    # 代码规模（架构漂移的粗信号）
    try:
        src = stack_root() / "src" / "agent_stack"
        counts = {}
        for d in sorted(p for p in src.iterdir()
                        if p.is_dir() and not p.name.startswith("_")):
            n = sum(1 for _ in d.rglob("*.py"))
            counts[d.name] = n
        return ("# 模块规模（.py 文件数）\n" +
                "、".join(f"{k}={v}" for k, v in counts.items()))
    except OSError as exc:
        # 这一节是给管理者看架构漂移用的粗信号：读不到必须写成"读不到"。
        # 整节消失会被读成"模块没变化"，那是相反的结论。
        return (f"# 模块规模（.py 文件数）\n- 读不到："
                f"{type(exc).__name__}: {exc}")
