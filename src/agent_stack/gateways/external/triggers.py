"""多触发源 intake —— Orca Bots 式触发面形状，落本项目现有入口。

设计借 stablyai/orca 的 Bots（MIT，只借触发面形状，不抄代码）：bot 从
Slack/Linear/GitHub/定时/webhook 接任务。本项目不引入 bot 实体与
Markdown 记忆（自主双角色与 topic 账本已覆盖），只补**触发源抽象**：
四类触发（webhook / 定时 / GitHub issue / 文件投递）统一归一化为
intake 请求，经现有外部入口 `gateways.external.api.submit` 受理——
闸门、每日配额、request_id 幂等、打标签与抢占全部复用那条管线，
不新造第二条 intake。

规矩
----
- **默认无触发源 = 行为不变**：`config/triggers.json` 不存在时
  `load_triggers()` 返回空表，本模块不被任何生产路径自动调用；
  谁来喂事件（HTTP 路由、定时器、目录轮询）由部署层决定。
- **幂等键即 request_id**：同一事件重放（webhook 重试、文件重扫、
  定时重触发同一时隙）落到同一个 topic，不建重复账。键由
  触发源名 + 事件稳定标识构成，目标内容变化而键相同会被现有
  intake 明确拒绝（request_id 已用于另一个目标），不静默覆盖。
- **webhook 签名 fail-closed**：配置了 `secret_env` 就必须验签，
  密钥只从环境变量读（不进配置文件、不进日志）；环境变量缺失、
  签名缺失或不符一律拒绝，不降级为不验。
- **来源标注**：`submitted_by=trigger:<name>`、note 记触发类型与
  来源链接，账本上能回答"这个 topic 是谁触发的"。
- 真 Slack/Linear 未联调：本模块只认通用 webhook 形状与 GitHub
  issue 形状，平台专属事件格式需部署层先转成这里的 payload。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

WEBHOOK = "webhook"
SCHEDULE = "schedule"
GITHUB_ISSUE = "github_issue"
FILE_DROP = "file_drop"
KINDS = (WEBHOOK, SCHEDULE, GITHUB_ISSUE, FILE_DROP)

#: api.submit 的目标长度上限（gateways/external/api.py 同口径）。
_GOAL_MAX = 2000
_REPLY_TO_MAX = 400


class TriggerError(ValueError):
    """触发配置或事件形状非法：明确拒绝，不静默跳过或猜。"""


@dataclass(frozen=True)
class TriggerConfig:
    """一个触发源的声明式配置（config/triggers.json 的一条）。"""

    name: str
    kind: str
    enabled: bool = True
    #: schedule 必填；其余类可作目标模板（{title}/{body} 占位）。
    goal_template: str = ""
    #: webhook HMAC 密钥所在环境变量名；空 = 不验签（仅限内网自用，
    #: 配置里写明才生效，缺省不自动开）。
    secret_env: str = ""
    #: github_issue：只受理这些 action（默认 opened/reopened）与
    #: 带任一指定 label 的 issue（空 = 不过滤 label）。
    actions: tuple[str, ...] = ("opened", "reopened")
    labels: tuple[str, ...] = ()
    #: file_drop：投递目录；处理后归档目录（空 = 不移动，靠幂等去重）。
    directory: str = ""
    archive_dir: str = ""
    #: schedule：间隔分钟（与 cron 二选一，都配时 interval 优先；
    #: cron 为五字段表达式，trigger_pump 按本地时间求值派发）。
    interval_minutes: int = 0
    cron: str = ""
    reply_to: str = ""

    def __post_init__(self):
        if not str(self.name or "").strip():
            raise TriggerError("触发源缺 name")
        if self.kind not in KINDS:
            raise TriggerError(
                f"触发源 {self.name!r} kind 未知：{self.kind!r}"
                f"（可选 {' / '.join(KINDS)}）")
        if self.kind == SCHEDULE and not self.goal_template.strip():
            raise TriggerError(f"定时触发源 {self.name!r} 缺 goal_template")
        if self.kind == FILE_DROP and not self.directory.strip():
            raise TriggerError(f"文件投递触发源 {self.name!r} 缺 directory")


@dataclass(frozen=True)
class NormalizedRequest:
    """归一化后的 intake 请求：字段与 api.submit 入参一一对应。"""

    goal: str
    submitted_by: str
    note: str
    request_id: str          # 幂等键
    reply_to: str = ""
    source: str = ""         # webhook/schedule/github_issue/file_drop
    trigger_name: str = ""
    meta: dict = field(default_factory=dict)


def _config_path() -> Path:
    """config/triggers.json（测试可 monkeypatch 本函数）。"""
    return Path(__file__).resolve().parents[4] / "config" / "triggers.json"


def load_triggers(path: Path | str | None = None) -> list[TriggerConfig]:
    """读触发配置。文件不存在 → 空表（行为不变）；坏文件 → 明确报错。

    形状：`{"triggers": [{name, kind, ...}, ...]}` 或直接是列表。
    只返回 enabled 的触发源；重名当场炸（幂等键靠名字隔离，
    重名会让两个源的事件互相冒充）。
    """
    p = Path(path) if path else _config_path()
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TriggerError(f"触发配置读不了：{p}: {exc}") from exc
    rows = data.get("triggers") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise TriggerError(f"触发配置形状非法（要列表或 {{triggers:[...]}}）：{p}")
    out: list[TriggerConfig] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise TriggerError(f"触发配置条目不是对象：{row!r}")
        cfg = TriggerConfig(
            name=str(row.get("name") or ""),
            kind=str(row.get("kind") or ""),
            enabled=bool(row.get("enabled", True)),
            goal_template=str(row.get("goal_template") or ""),
            secret_env=str(row.get("secret_env") or ""),
            actions=tuple(str(a) for a in (row.get("actions")
                                           or ("opened", "reopened"))),
            labels=tuple(str(x) for x in (row.get("labels") or ())),
            directory=str(row.get("directory") or ""),
            archive_dir=str(row.get("archive_dir") or ""),
            interval_minutes=int(row.get("interval_minutes") or 0),
            cron=str(row.get("cron") or ""),
            reply_to=str(row.get("reply_to") or ""))
        if cfg.name in seen:
            raise TriggerError(f"触发源重名：{cfg.name!r}")
        seen.add(cfg.name)
        if cfg.enabled:
            out.append(cfg)
    return out


def _compose_goal(title: str, body: str, template: str = "") -> str:
    """拼目标并守 api.submit 的 2000 字上限：截断留痕不静默。"""
    title, body = str(title or "").strip(), str(body or "").strip()
    if template.strip():
        goal = template.replace("{title}", title).replace("{body}", body)
    else:
        goal = title if not body else f"{title}\n\n{body}" if title else body
    goal = goal.strip()
    if len(goal) > _GOAL_MAX:
        goal = goal[:_GOAL_MAX - 20].rstrip() + "\n…（触发正文已截断）"
    if len(goal) < 4:
        raise TriggerError("触发事件拼不出有效目标（至少 4 个字）")
    return goal


def _request(cfg: TriggerConfig, *, goal: str, event_key: str,
             note: str, reply_to: str = "", meta: dict | None = None
             ) -> NormalizedRequest:
    if not str(event_key or "").strip():
        raise TriggerError(f"触发源 {cfg.name!r} 事件缺稳定标识，无法幂等")
    return NormalizedRequest(
        goal=goal,
        submitted_by=f"trigger:{cfg.name}"[:200],
        note=note[:400],
        request_id=f"trigger:{cfg.name}:{event_key}",
        reply_to=(reply_to or cfg.reply_to)[:_REPLY_TO_MAX],
        source=cfg.kind, trigger_name=cfg.name, meta=dict(meta or {}))


# ── 四类归一化 ─────────────────────────────────────────────────────


def normalize_webhook(cfg: TriggerConfig, payload: dict) -> NormalizedRequest:
    """通用 webhook：{id/event_id, title, body/text/goal, sender, url}。"""
    if not isinstance(payload, dict):
        raise TriggerError("webhook payload 不是对象")
    event_key = str(payload.get("id") or payload.get("event_id") or "")
    title = str(payload.get("title") or "")
    body = str(payload.get("body") or payload.get("text")
               or payload.get("goal") or "")
    sender = str(payload.get("sender") or payload.get("user") or "")
    return _request(
        cfg, goal=_compose_goal(title, body, cfg.goal_template),
        event_key=event_key,
        note=f"webhook 触发{f' by {sender}' if sender else ''}",
        reply_to=str(payload.get("url") or ""),
        meta={"sender": sender})


def normalize_schedule(cfg: TriggerConfig, payload: dict | None = None
                       ) -> NormalizedRequest:
    """定时：payload 带时隙标识 {slot/scheduled_for}，同槽重触发幂等。"""
    payload = payload or {}
    slot = str(payload.get("slot") or payload.get("scheduled_for") or "")
    if not slot:
        raise TriggerError("定时触发缺时隙标识 slot/scheduled_for，无法幂等")
    # 目标必须带时隙区分：intake 按同名目标去重，模板每槽一字不差
    # 会让周期任务只建第一个 topic、后续时隙静默落回旧账。模板可用
    # {slot} 占位自控位置；没写占位就追加时隙行。
    template = cfg.goal_template.replace("{slot}", slot)
    if "{slot}" not in cfg.goal_template:
        template = template.rstrip() + f"\n\n（定时时隙 {slot}）"
    return _request(
        cfg, goal=_compose_goal("", "", template),
        event_key=f"slot:{slot}",
        note=f"定时触发 slot={slot}",
        meta={"slot": slot, "cron": cfg.cron,
              "interval_minutes": cfg.interval_minutes})


def is_due(cfg: TriggerConfig, *, last_run: datetime | None,
           now: datetime) -> bool:
    """定时到期判定：interval 型按间隔，cron 型按本地时间求值
    （cron_expr.due_slot，含首次补派窗口口径）。两者都配时
    interval 优先，与 trigger_pump 一致。cron 表达式非法抛
    CronError 明说，不返回 False 装未到期。"""
    if cfg.kind != SCHEDULE:
        return False
    if cfg.interval_minutes > 0:
        if last_run is None:
            return True
        return now - last_run >= timedelta(minutes=cfg.interval_minutes)
    if cfg.cron.strip():
        from agent_stack.gateways.external import cron_expr as CRON
        return CRON.is_due(cfg.cron, now, last_run=last_run)
    return False


def normalize_github_issue(cfg: TriggerConfig, payload: dict
                           ) -> NormalizedRequest | None:
    """GitHub issues webhook 形状。不受理的 action/label 返回 None
    （这是过滤不是错误）；形状坏掉抛 TriggerError。"""
    if not isinstance(payload, dict) or not isinstance(payload.get("issue"), dict):
        raise TriggerError("github_issue payload 缺 issue 对象")
    action = str(payload.get("action") or "")
    if cfg.actions and action not in cfg.actions:
        return None
    issue = payload["issue"]
    labels = [str(x.get("name") or "") if isinstance(x, dict) else str(x)
              for x in (issue.get("labels") or [])]
    if cfg.labels and not (set(labels) & set(cfg.labels)):
        return None
    repo = str((payload.get("repository") or {}).get("full_name") or "")
    number = issue.get("number")
    if not repo or number is None:
        raise TriggerError("github_issue payload 缺 repository.full_name/issue.number")
    # 幂等键：投递 id 优先（同一次投递重试去重）；没有就用
    # repo#号+action+updated_at（同状态重放去重，issue 更新后可再触发）。
    delivery = str(payload.get("delivery_id") or "")
    event_key = delivery or (
        f"{repo}#{number}:{action}:{issue.get('updated_at') or ''}")
    user = str((issue.get("user") or {}).get("login") or "")
    return _request(
        cfg,
        goal=_compose_goal(str(issue.get("title") or ""),
                           str(issue.get("body") or ""), cfg.goal_template),
        event_key=event_key,
        note=f"GitHub issue {repo}#{number} {action}"
             f"{f' by {user}' if user else ''}",
        reply_to=str(issue.get("html_url") or ""),
        meta={"repo": repo, "number": number, "action": action,
              "labels": labels})


def scan_file_drop(cfg: TriggerConfig) -> list[NormalizedRequest]:
    """扫描投递目录的 .md/.txt/.json 文件，逐个归一化。

    幂等键 = 文件名 + 内容 sha256：同文件重扫去重，内容改了是新事件。
    .json 文件认 {title, body/goal} 形状；其余文件首行作标题、全文作正文。
    目录不存在返回空表（部署层还没建目录不是错误）。
    """
    root = Path(cfg.directory).expanduser()
    if not root.is_dir():
        return []
    out: list[NormalizedRequest] = []
    for p in sorted(root.iterdir()):
        if not p.is_file() or p.suffix.lower() not in (".md", ".txt", ".json"):
            continue
        raw = p.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()[:16]
        text = raw.decode("utf-8", errors="replace")
        title, body = p.stem, text
        if p.suffix.lower() == ".json":
            try:
                data = json.loads(text)
            except ValueError as exc:
                raise TriggerError(f"投递文件不是合法 JSON：{p.name}: {exc}") from exc
            if isinstance(data, dict):
                title = str(data.get("title") or p.stem)
                body = str(data.get("body") or data.get("goal") or "")
        out.append(_request(
            cfg, goal=_compose_goal(title, body, cfg.goal_template),
            event_key=f"file:{p.name}:{digest}",
            note=f"文件投递 {p.name}",
            meta={"path": str(p), "sha256_16": digest}))
    return out


def normalize(cfg: TriggerConfig, payload: dict | None = None
              ) -> NormalizedRequest | None:
    """按 kind 分发归一化。file_drop 不走这里（用 scan_file_drop 批量）。"""
    if cfg.kind == WEBHOOK:
        return normalize_webhook(cfg, payload or {})
    if cfg.kind == SCHEDULE:
        return normalize_schedule(cfg, payload)
    if cfg.kind == GITHUB_ISSUE:
        return normalize_github_issue(cfg, payload or {})
    raise TriggerError(f"{cfg.kind} 触发源用 scan_file_drop 批量扫描，不走单事件归一化")


# ── webhook 签名 ───────────────────────────────────────────────────


def verify_webhook_signature(cfg: TriggerConfig, body: bytes,
                             signature: str) -> bool:
    """HMAC-SHA256 验签。未配 secret_env → True（配置显式选择不验）；
    配了但环境变量缺失/签名缺失/不符 → False（fail-closed）。
    认 GitHub 式 `sha256=<hex>` 与裸 hex 两种头形状。"""
    if not cfg.secret_env:
        return True
    secret = os.environ.get(cfg.secret_env, "")
    sig = str(signature or "").strip()
    if sig.lower().startswith("sha256="):
        sig = sig[7:]
    if not secret or not sig:
        return False
    expected = hmac.new(secret.encode("utf-8"), body or b"",
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig.lower())


# ── 接线：走现有外部 intake ────────────────────────────────────────


def dispatch(req: NormalizedRequest, *, store=None):
    """把归一化请求交给现有外部入口受理（api.submit）。

    闸门/配额/幂等/打标签/抢占全在那条管线里；本函数只做字段映射。
    返回 api.SubmitResult（ok/topic/created/error）。
    """
    from agent_stack.gateways.external import api as EXT_API
    return EXT_API.submit(req.goal, submitted_by=req.submitted_by,
                          note=req.note, request_id=req.request_id,
                          reply_to=req.reply_to, store=store)


def dispatch_event(cfg: TriggerConfig, payload: dict | None = None, *,
                   body: bytes = b"", signature: str = "", store=None):
    """单事件全流程：验签（webhook/github）→ 归一化 → 受理。

    返回 (NormalizedRequest|None, SubmitResult|None)：过滤掉的事件
    （如不受理的 issue action）两者皆 None；验签失败抛 TriggerError。
    """
    if cfg.kind in (WEBHOOK, GITHUB_ISSUE) and cfg.secret_env:
        raw = body or json.dumps(payload or {}, ensure_ascii=False,
                                 sort_keys=True).encode("utf-8")
        if not verify_webhook_signature(cfg, raw, signature):
            raise TriggerError(f"触发源 {cfg.name!r} webhook 签名校验失败，拒绝受理")
    req = normalize(cfg, payload)
    if req is None:
        return None, None
    return req, dispatch(req, store=store)


def dispatch_file_drop(cfg: TriggerConfig, *, store=None) -> list[tuple]:
    """扫描并逐个受理文件投递；配了 archive_dir 且受理成功才归档移动
    （受理失败的文件留在原地等下轮，不静默吞掉）。"""
    results = []
    for req in scan_file_drop(cfg):
        result = dispatch(req, store=store)
        results.append((req, result))
        if result.ok and cfg.archive_dir:
            src = Path(req.meta["path"])
            dst_dir = Path(cfg.archive_dir).expanduser()
            dst_dir.mkdir(parents=True, exist_ok=True)
            src.replace(dst_dir / src.name)
    return results


__all__ = ["WEBHOOK", "SCHEDULE", "GITHUB_ISSUE", "FILE_DROP", "KINDS",
           "TriggerError", "TriggerConfig", "NormalizedRequest",
           "load_triggers", "normalize", "normalize_webhook",
           "normalize_schedule", "normalize_github_issue", "scan_file_drop",
           "is_due", "verify_webhook_signature", "dispatch",
           "dispatch_event", "dispatch_file_drop"]
