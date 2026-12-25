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
- **签名变体按源声明**：`signature_scheme` 可选
  `github`（`X-Hub-Signature-256: sha256=<hex>`）/ `slack`
  （`X-Slack-Signature: v0=<hex>`，签名串 `v0:<ts>:<body>`，
  `X-Slack-Request-Timestamp` 超 5 分钟窗拒绝防重放）/ `linear`
  （`Linear-Signature` 裸 hex，body 内 `webhookTimestamp` 毫秒
  超 60 秒窗拒绝，Linear 官方口径）；空 = 通用 HMAC（认
  `sha256=` 前缀与裸 hex，旧行为不变）。声明了 scheme 却没配
  `secret_env` 是配置错误，配置期就炸，不静默降级不验。
- **payload 形状随 scheme 选**（第二十七批）：声明了平台 scheme
  就只认该平台事件形状（Slack Events API / Linear webhook /
  GitHub webhook），通用形状喂给平台源是形状不符、明确拒绝，
  与签名层不跨变体兜底同口径；空 scheme 仍认通用形状不变。
  结构合法但不受理的事件（Slack 非消息事件/bot 消息、Linear
  非 Issue/remove、GitHub ping/未处理事件类型/不受理的
  action）返回 None 走过滤口径（gateway 202），形状坏掉
  （缺关键字段/类型不对）抛 TriggerError（gateway 400）。
  Slack `url_verification` 不是任务事件：验签后由
  `platform_challenge()` 取 challenge 应答，不建 topic。
- **Slack 受理类型可配**（第二十八批）：`slack_events` 独立开关
  `app_mention` / `message` 两类，默认两类都受理（旧行为不变）；
  只开 `app_mention` 可避免频道每条真人消息都建 topic。关掉的
  类型是结构合法但不受理，过滤返回 None（gateway 202，note 经
  `filter_reason()` 明说哪类被关）。未知类型/空集/非 slack 源
  声明都在配置期拒绝，不假装生效。
- **Slack slash command 默认关**（第三十一批）：`slack_slash_commands`
  是命令白名单（如 `["/agent"]`），不写/空 = 不受理 slash
  command（旧行为不变）。Slack 以
  `application/x-www-form-urlencoded` 投递，验签同 v0 口径
  （签名覆盖原始 form 字节）；归一化取 command/text/user/
  channel，幂等键 = trigger_id。`response_url` 不回发也不
  落账（只受理建 topic，应答走 ephemeral 明说，交付取回走
  既有 outbox/控制台）；不在白名单的命令与空 text 过滤
  明说，未开启时 gateway 同样 ephemeral 明说未建 topic。
  非 slack 源声明非空白名单配置期拒绝假装生效。
- **Linear/GitHub 新增类型默认关**（第二十九批）：`linear_events`
  默认只开 `issue`，`comment` / `project` 配置开启才受理
  （评论每条建 topic 噪音高）；`github_events` 默认
  `issues` / `pull_request` / `push`，`workflow_run` 配置开启
  才受理，且只受理 `completed` + 失败结论
  （failure/timed_out/startup_failure，CI 变红才是任务；
  成功/取消/进行中过滤）。开关形态与 `slack_events` 同构
  （列表 = 开启集合，布尔对象 = 逐类开关、缺省类保持默认），
  未知/空集/非对应平台源声明配置期拒绝。Linear Comment 只
  受理 create（编辑不是新任务），Project 受理 create/update，
  remove 一律过滤。
- **GitHub release/discussion 默认关**（第三十三批）：
  `github_events` 合法域扩 `release` / `discussion`，默认仍
  只开 issues/pull_request/push，配置开启才受理。release 只
  受理 `published`（created 是草稿落账、prereleased/released/
  edited/deleted 等一律过滤，正式发布才是任务）；discussion
  只受理 `created`（edited/deleted/answered 等过滤，同
  Comment 口径）。开启后关键字段缺失/类型不对（release 缺
  id/tag_name、discussion 缺 number 与 id/title、draft 与
  published 矛盾）抛 TriggerError 明确拒绝，不编造版本名/
  标题/链接；未开启/非受理 action 过滤的 202 note 经
  `filter_reason()` 明说。
- **Linear Cycle/Document 默认关**（第三十二批）：`linear_events`
  合法域扩 `cycle` / `document`，默认仍只开 `issue`，配置开启
  才受理。Cycle 受理 create 与带 `completedAt` 的 update
  （新周期规划与周期收尾才是任务；进度类 update 随 issue 增减
  高频触发，过滤防噪音）；Document 只受理 create（编辑同
  Comment 口径，不是新任务）。开启后关键字段缺失/类型不对
  （Cycle 缺 id/startsAt/endsAt 或 name 与 number 都没有、
  Document 缺 id/title）抛 TriggerError 明确拒绝，不编造
  名称/日期/链接；未开启/remove/编辑类过滤的 202 note 经
  `filter_reason()` 明说。
- **Slack blocks 富文本**（第三十一批）：event 带 `blocks` 时
  从 rich_text（section/list/preformatted/quote 与内联
  text/link/user/channel/emoji 等）/ section（text+fields）/
  header / context 提取文本拼正文，提取结果优先于 `text`
  兜底字段；纯 blocks 无 `text` 也能受理。已知形状坏掉
  （blocks 非列表、文本对象/内联元素字段类型不对）抛
  TriggerError 明确拒绝，不拿 repr 拼正文、不静默忽略；
  未知 block/内联类型跳过不编造（Slack 新增类型向前兼容），
  提取为空时回退 `text`，两者都空才按正文为空拒绝。
  meta 记 `body_source=blocks|text` 留痕正文来源。
- **Slack attachments 附件面**（第三十二批）：event 带
  `attachments` 时逐个提取 pretext/title（带 title_link 拼
  链接）/text/fields（title：value），attachment 内嵌
  `blocks` 走同一 blocks 提取；`fallback` 是给不支持附件
  渲染的客户端的摘要，只在该附件提取不到其它文本时才用，
  避免与 title/text 重复。正文优先链与 blocks 同口径：
  blocks > attachments > text，纯 attachments 无 text 也
  受理，提取为空回退下一面；已知形状坏掉（attachments 非
  列表、文本字段非字符串、fields 形状不对）抛 TriggerError
  明确拒绝，有 blocks/text 兜底也不静默忽略。
  meta 记 `body_source=blocks|attachments|text`。
- **受理账本**（第三十四批）：每次 dispatch 结果（受理/
  过滤/拒绝 + 原因 + 幂等键）只追加进
  `~/life/trigger-dispatch-events.jsonl`
  （gateways/external/trigger_ledger.py），脱敏不存正文，
  控制台 triggers 面与 swarm doctor 读计数——被过滤/拒绝
  不建 topic 的事件从此有流水可查。账本写失败明确抛错
  让对面重试（受理重试靠幂等键落回同一 topic）；
  `AGENT_STACK_TRIGGER_LEDGER=off` 可显式关闭、设路径可
  改落点。裸 `dispatch()` 调用不落账（那是 a2a 等调用方
  的通用受理面，各有自己的账本）；gateway 入口层拒绝
  （未知触发源/配置坏/challenge 应答）不进账本，已知源
  的验签拒绝进。
- 真 Slack/Linear/GitHub 未联调：签名与 payload 形状按各平台
  公开文档钉住，假 payload 契约测试覆盖；真平台事件字段
  变体（如 Linear data 嵌套差异）未实测。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl

from agent_stack.gateways.external import trigger_ledger as LEDGER
from agent_stack.gateways.message.flows import trigger_subject

WEBHOOK = "webhook"
SCHEDULE = "schedule"
GITHUB_ISSUE = "github_issue"
FILE_DROP = "file_drop"
KINDS = (WEBHOOK, SCHEDULE, GITHUB_ISSUE, FILE_DROP)

#: 签名变体（空 = 通用 HMAC 旧口径）。各平台头形状见模块头。
SIGNATURE_SCHEMES = ("github", "slack", "linear")
#: scheme → gateway 该读的签名头（单一事实源，gateway 不自拼）。
SIGNATURE_HEADERS = {
    "github": ("X-Hub-Signature-256",),
    "slack": ("X-Slack-Signature",),
    "linear": ("Linear-Signature",),
    "": ("X-Hub-Signature-256", "X-Signature-256",
         "X-Webhook-Signature", "X-Signature"),
}
#: Slack 防重放时间窗（官方口径 5 分钟）；Linear 官方建议 60 秒。
SLACK_REPLAY_WINDOW_S = 300
#: Slack 可受理事件类型（slack_events 开关的合法域）；其余合法
#: 事件走过滤（None），不报错。默认两类全开 = 旧行为。
SLACK_EVENT_TYPES = ("app_mention", "message")
#: Slack slash command 名形状（slack_slash_commands 白名单合法域）：
#: 斜杠 + 小写字母/数字开头，其后小写字母/数字/连字符/下划线。
_SLACK_SLASH_COMMAND = re.compile(r"^/[a-z0-9][a-z0-9_-]*$")
#: Linear 可受理对象类型（linear_events 开关的合法域，值是
#: payload type 的小写）；默认只开 issue = 旧行为，comment /
#: project / cycle / document 配置开启才受理。其余类型
#: （Initiative 等）过滤不报错。
LINEAR_EVENT_TYPES = ("issue", "comment", "project", "cycle",
                      "document")
LINEAR_DEFAULT_EVENTS = ("issue",)
#: GitHub 可受理事件类型（github_events 开关的合法域）；默认
#: issues/pull_request/push = 旧行为，workflow_run / release /
#: discussion 配置开启才受理（workflow_run 只受理
#: completed+失败结论、release 只 published、discussion 只
#: created）。ping 与其余事件类型过滤不报错。
GITHUB_EVENT_TYPES = ("issues", "pull_request", "push", "workflow_run",
                      "release", "discussion")
GITHUB_DEFAULT_EVENTS = ("issues", "pull_request", "push")
#: workflow_run 受理的失败结论词表（CI 变红才是任务）。
WORKFLOW_FAILURE_CONCLUSIONS = ("failure", "timed_out",
                                "startup_failure")
LINEAR_REPLAY_WINDOW_S = 60

#: api.submit 的目标长度上限（gateways/external/api.py 同口径）。
_GOAL_MAX = 2000
_REPLY_TO_MAX = 400


class TriggerError(ValueError):
    """触发配置或事件形状非法：明确拒绝，不静默跳过或猜。"""


def _validate_event_switch(name: str, field_name: str, events,
                           types: tuple[str, ...],
                           default: tuple[str, ...],
                           applicable: bool, platform: str
                           ) -> tuple[str, ...]:
    """事件类型开关配置期校验（三平台同构）：非空、合法域内、
    不重复；非对应平台源声明非默认值拒绝假装生效。"""
    if isinstance(events, list):
        events = tuple(events)
    if not isinstance(events, tuple) or not events:
        raise TriggerError(
            f"触发源 {name!r} {field_name} 至少开启一类"
            f"（{' / '.join(types)}）；全关请用 "
            "enabled=false，不用空集假装配置")
    unknown = [e for e in events if e not in types]
    if unknown:
        raise TriggerError(
            f"触发源 {name!r} {field_name} 未知类型："
            f"{unknown!r}（可选 {' / '.join(types)}）")
    if len(set(events)) != len(events):
        raise TriggerError(
            f"触发源 {name!r} {field_name} 重复声明："
            f"{list(events)!r}")
    if not applicable and tuple(events) != default:
        raise TriggerError(
            f"触发源 {name!r} 不是 {platform} 源，"
            f"{field_name} 无意义，拒绝假装生效")
    return tuple(events)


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
    #: 签名变体 github/slack/linear；空 = 通用 HMAC。声明 scheme
    #: 必须同时配 secret_env，且只对 webhook/github_issue 有意义。
    signature_scheme: str = ""
    #: slack 源受理的事件类型（app_mention/message 独立开关）；
    #: 默认两类都受理。只对 signature_scheme=slack 有意义，
    #: 非 slack 源声明非默认值是配置错误（拒绝假装生效）。
    slack_events: tuple[str, ...] = SLACK_EVENT_TYPES
    #: slack 源受理的 slash command 白名单（如 ("/agent",)）；
    #: 默认空 = 不受理 slash command（旧行为不变）。只对
    #: signature_scheme=slack 有意义，非 slack 源声明非空
    #: 白名单是配置错误（拒绝假装生效）。
    slack_slash_commands: tuple[str, ...] = ()
    #: linear 源受理的对象类型（issue/comment/project/cycle/
    #: document）；默认只开 issue。只对 signature_scheme=linear
    #: 有意义，非 linear 源声明非默认值是配置错误（拒绝假装生效）。
    linear_events: tuple[str, ...] = LINEAR_DEFAULT_EVENTS
    #: github webhook 源受理的事件类型（issues/pull_request/
    #: push/workflow_run/release/discussion）；默认前三类。
    #: 只对 kind=webhook +
    #: signature_scheme=github 有意义，其余源声明非默认值是
    #: 配置错误（github_issue kind 只认 issues 形状）。
    github_events: tuple[str, ...] = GITHUB_DEFAULT_EVENTS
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
        # name 即主体实例名（submitted_by=trigger:<name>）：走 flows
        # 构造器校验，拼不出通信矩阵认得的主体就在配置期明确报错，
        # 不等派发时才产出不可解析的标注。构造结果须与手拼逐字节
        # 一致，带首尾空白的名字同样拒绝（标注与 name 不许漂移）。
        try:
            subject = trigger_subject(self.name)
        except ValueError as exc:
            raise TriggerError(
                f"触发源 name {self.name!r} 不是合法主体实例名：{exc}"
            ) from exc
        if subject[len("trigger:"):] != self.name:
            raise TriggerError(
                f"触发源 name {self.name!r} 含首尾空白，"
                "主体标注会与 name 漂移")
        if self.kind not in KINDS:
            raise TriggerError(
                f"触发源 {self.name!r} kind 未知：{self.kind!r}"
                f"（可选 {' / '.join(KINDS)}）")
        if self.signature_scheme not in ("",) + SIGNATURE_SCHEMES:
            raise TriggerError(
                f"触发源 {self.name!r} signature_scheme 未知："
                f"{self.signature_scheme!r}"
                f"（可选 {' / '.join(SIGNATURE_SCHEMES)}，空=通用）")
        if self.signature_scheme and not self.secret_env:
            raise TriggerError(
                f"触发源 {self.name!r} 声明了 signature_scheme="
                f"{self.signature_scheme} 却没配 secret_env，"
                "拒绝静默降级为不验签")
        if self.signature_scheme and self.kind not in (WEBHOOK,
                                                       GITHUB_ISSUE):
            raise TriggerError(
                f"触发源 {self.name!r} kind={self.kind} 不走 HTTP "
                "签名，signature_scheme 无意义，拒绝假装生效")
        if self.kind == GITHUB_ISSUE and \
                self.signature_scheme not in ("", "github"):
            raise TriggerError(
                f"触发源 {self.name!r} kind=github_issue 只认 "
                f"github 签名/payload 形状，signature_scheme="
                f"{self.signature_scheme} 对不上，配置期拒绝")
        object.__setattr__(self, "slack_events", _validate_event_switch(
            self.name, "slack_events", self.slack_events,
            SLACK_EVENT_TYPES, SLACK_EVENT_TYPES,
            self.signature_scheme == "slack", "slack"))
        slash = self.slack_slash_commands
        if isinstance(slash, list):
            slash = tuple(slash)
        if not isinstance(slash, tuple) or \
                not all(isinstance(c, str) for c in slash):
            raise TriggerError(
                f"触发源 {self.name!r} slack_slash_commands 必须是"
                f"命令字符串列表（如 ['/agent']），收到 {slash!r}")
        bad_slash = [c for c in slash
                     if not _SLACK_SLASH_COMMAND.match(c)]
        if bad_slash:
            raise TriggerError(
                f"触发源 {self.name!r} slack_slash_commands 命令名"
                f"非法：{bad_slash!r}（斜杠 + 小写字母/数字/"
                "连字符/下划线，如 '/agent'）")
        if len(set(slash)) != len(slash):
            raise TriggerError(
                f"触发源 {self.name!r} slack_slash_commands "
                f"重复声明：{list(slash)!r}")
        if slash and self.signature_scheme != "slack":
            raise TriggerError(
                f"触发源 {self.name!r} 不是 slack 源，"
                "slack_slash_commands 无意义，拒绝假装生效")
        object.__setattr__(self, "slack_slash_commands", slash)
        object.__setattr__(self, "linear_events", _validate_event_switch(
            self.name, "linear_events", self.linear_events,
            LINEAR_EVENT_TYPES, LINEAR_DEFAULT_EVENTS,
            self.signature_scheme == "linear", "linear"))
        object.__setattr__(self, "github_events", _validate_event_switch(
            self.name, "github_events", self.github_events,
            GITHUB_EVENT_TYPES, GITHUB_DEFAULT_EVENTS,
            self.kind == WEBHOOK and self.signature_scheme == "github",
            "github webhook"))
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


def _parse_event_switch(row: dict, field_name: str,
                        types: tuple[str, ...],
                        default: tuple[str, ...]) -> tuple[str, ...]:
    """事件类型开关配置解析（三平台同构）：列表 = 开启的类型
    集合；对象 = 逐类布尔开关（缺省的类保持默认开/关）。不写
    = 默认集合（旧行为）。形状不对当场报错，不猜（字符串不是
    列表、开关值不是布尔等）。合法域/空集/非对应平台源声明
    由 TriggerConfig 配置期校验。
    """
    if field_name not in row or row[field_name] is None:
        return default
    raw = row[field_name]
    if isinstance(raw, dict):
        for key, value in raw.items():
            if key not in types:
                raise TriggerError(
                    f"{field_name} 未知类型：{key!r}"
                    f"（可选 {' / '.join(types)}）")
            if not isinstance(value, bool):
                raise TriggerError(
                    f"{field_name}.{key} 必须是布尔开关，"
                    f"收到 {value!r}")
        return tuple(e for e in types
                     if raw.get(e, e in default))
    if isinstance(raw, list):
        if not all(isinstance(e, str) for e in raw):
            raise TriggerError(
                f"{field_name} 列表元素必须是字符串：{raw!r}")
        return tuple(raw)
    raise TriggerError(
        f"{field_name} 必须是类型列表（如 [{types[0]!r}]）或"
        f"布尔开关对象，收到 {raw!r}")


def _parse_slash_commands(row: dict) -> tuple[str, ...]:
    """slack_slash_commands 配置解析：命令字符串列表，不写/空
    = 不受理 slash command（默认关）。形状不对当场报错，不猜
    （单个字符串不是列表、布尔开关不是白名单）；命令名合法域/
    重复/非 slack 源声明由 TriggerConfig 配置期校验。"""
    if "slack_slash_commands" not in row or \
            row["slack_slash_commands"] is None:
        return ()
    raw = row["slack_slash_commands"]
    if not isinstance(raw, list) or \
            not all(isinstance(c, str) for c in raw):
        raise TriggerError(
            "slack_slash_commands 必须是命令字符串列表"
            f"（如 ['/agent']），收到 {raw!r}")
    return tuple(raw)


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
            signature_scheme=str(row.get("signature_scheme") or ""),
            slack_events=_parse_event_switch(
                row, "slack_events", SLACK_EVENT_TYPES,
                SLACK_EVENT_TYPES),
            slack_slash_commands=_parse_slash_commands(row),
            linear_events=_parse_event_switch(
                row, "linear_events", LINEAR_EVENT_TYPES,
                LINEAR_DEFAULT_EVENTS),
            github_events=_parse_event_switch(
                row, "github_events", GITHUB_EVENT_TYPES,
                GITHUB_DEFAULT_EVENTS),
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
        submitted_by=trigger_subject(cfg.name)[:200],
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


# ── 平台 payload 归一化（验签之后，形状随 scheme 选）──────────────

_SLACK_MENTION = re.compile(r"<@[A-Za-z0-9]+(?:\|[^>]*)?>\s*")


def _strip_slack_mention_prefix(text: str) -> str:
    """只剥正文开头的 @提及前缀（app_mention 的 @机器人）。

    正文中间的提及是任务内容（如附件 fields 里的值班人
    <@U9>、blocks fields 的负责人），全文替换会误删，
    只剥行首连续提及。
    """
    cleaned = text.lstrip()
    while True:
        stripped = _SLACK_MENTION.sub("", cleaned, count=1) \
            if _SLACK_MENTION.match(cleaned) else cleaned
        if stripped == cleaned:
            return cleaned.strip()
        cleaned = stripped.lstrip()
#: message 子类型里只有广播回复是真人新消息，其余（编辑/删除/
#: bot/入群等）过滤，防 bot 自触发回环与旧消息重复建账。
_SLACK_MESSAGE_SUBTYPES = ("", "thread_broadcast")


def _slack_text_obj(obj: object, where: str) -> str:
    """Block Kit 文本对象 {type: mrkdwn|plain_text, text} 取文本。

    形状不对抛 TriggerError：文本字段不是字符串时拿 str() 拼
    正文等于编造，宁可明确拒绝让部署层看见形状漂移。
    """
    if not isinstance(obj, dict) \
            or obj.get("type") not in ("mrkdwn", "plain_text") \
            or not isinstance(obj.get("text"), str):
        raise TriggerError(f"Slack blocks {where} 不是文本对象形状"
                           "（{{type: mrkdwn|plain_text, text: str}}）")
    return obj["text"]


def _slack_inline_text(elements: object, where: str) -> str:
    """rich_text 内联元素列拼一行文本。

    已知类型字段类型不对抛 TriggerError；未知类型跳过不编造
    （Slack 新增内联类型向前兼容，跳过不等于伪造其内容）。
    提及类元素还原成 mrkdwn 形状（<@U…> 等），与 text 字段
    同口径，后续剥 @机器人 前缀逻辑不用分叉。
    """
    if not isinstance(elements, list):
        raise TriggerError(f"Slack blocks {where} elements 不是列表")
    parts: list[str] = []
    for i, el in enumerate(elements):
        at = f"{where}[{i}]"
        if not isinstance(el, dict) \
                or not isinstance(el.get("type"), str) \
                or not el["type"]:
            raise TriggerError(f"Slack blocks {at} 不是带 type 的对象")
        kind = el["type"]
        if kind == "text":
            if not isinstance(el.get("text"), str):
                raise TriggerError(f"Slack blocks {at} text 不是字符串")
            parts.append(el["text"])
        elif kind == "link":
            url = el.get("url")
            label = el.get("text")
            if not isinstance(url, str) or not url \
                    or (label is not None
                        and not isinstance(label, str)):
                raise TriggerError(f"Slack blocks {at} link 缺 url 字符串")
            parts.append(f"{label} ({url})"
                         if label and label != url else url)
        elif kind in ("user", "channel", "usergroup"):
            key = {"user": "user_id", "channel": "channel_id",
                   "usergroup": "usergroup_id"}[kind]
            ident = el.get(key)
            if not isinstance(ident, str) or not ident:
                raise TriggerError(f"Slack blocks {at} {kind} 缺 {key}")
            parts.append({"user": f"<@{ident}>",
                          "channel": f"<#{ident}>",
                          "usergroup": f"<!subteam^{ident}>"}[kind])
        elif kind == "emoji":
            name = el.get("name")
            if not isinstance(name, str) or not name:
                raise TriggerError(f"Slack blocks {at} emoji 缺 name")
            parts.append(f":{name}:")
        elif kind == "broadcast":
            rng = el.get("range")
            if rng not in ("here", "channel", "everyone"):
                raise TriggerError(
                    f"Slack blocks {at} broadcast range 不在词表")
            parts.append(f"@{rng}")
        elif kind == "date":
            fallback = el.get("fallback")
            stamp = el.get("timestamp")
            if isinstance(fallback, str) and fallback:
                parts.append(fallback)
            elif isinstance(stamp, (int, float)) \
                    and not isinstance(stamp, bool):
                parts.append(str(int(stamp)))
            else:
                raise TriggerError(
                    f"Slack blocks {at} date 缺 fallback/timestamp")
        elif kind == "color":
            if not isinstance(el.get("value"), str):
                raise TriggerError(f"Slack blocks {at} color 缺 value")
            # 颜色不承载任务文本，校验形状后不拼进正文。
        # 未知内联类型：跳过，不编造其文本。
    return "".join(parts)


def _slack_rich_text_lines(block: dict, where: str) -> list[str]:
    """rich_text block → 行列表（section/list/preformatted/quote）。"""
    elements = block.get("elements")
    if not isinstance(elements, list):
        raise TriggerError(f"Slack blocks {where} rich_text 缺 elements 列表")
    lines: list[str] = []
    for i, sub in enumerate(elements):
        at = f"{where}.elements[{i}]"
        if not isinstance(sub, dict) \
                or not isinstance(sub.get("type"), str) \
                or not sub["type"]:
            raise TriggerError(f"Slack blocks {at} 不是带 type 的对象")
        kind = sub["type"]
        if kind in ("rich_text_section", "rich_text_preformatted"):
            lines.append(_slack_inline_text(sub.get("elements"), at))
        elif kind == "rich_text_quote":
            text = _slack_inline_text(sub.get("elements"), at)
            lines.append(f"> {text}" if text.strip() else "")
        elif kind == "rich_text_list":
            style = sub.get("style", "bullet")
            indent = sub.get("indent", 0)
            items = sub.get("elements")
            if style not in ("bullet", "ordered") \
                    or not isinstance(indent, int) \
                    or isinstance(indent, bool) or indent < 0 \
                    or not isinstance(items, list):
                raise TriggerError(
                    f"Slack blocks {at} rich_text_list 形状不对")
            pad = "  " * min(indent, 10)
            for j, item in enumerate(items):
                if not isinstance(item, dict) \
                        or item.get("type") != "rich_text_section":
                    raise TriggerError(
                        f"Slack blocks {at}[{j}] 不是 rich_text_section")
                text = _slack_inline_text(
                    item.get("elements"), f"{at}[{j}]")
                mark = f"{j + 1}. " if style == "ordered" else "- "
                lines.append(f"{pad}{mark}{text}")
        # 未知 rich_text 子类型：跳过，不编造。
    return lines


def extract_slack_blocks_text(blocks: object) -> str:
    """Slack Block Kit blocks → 纯文本正文（行间 \\n）。

    认 rich_text / section（text+fields）/ header / context，
    image 的 title/alt_text 是真文本一并取；divider/actions
    等无文本 block 与未知类型跳过不编造。已知形状坏掉抛
    TriggerError 明确拒绝。提取为空返回空串，由调用方决定
    回退 text 字段还是按正文为空拒绝。
    """
    if not isinstance(blocks, list):
        raise TriggerError("Slack event blocks 不是列表，形状不符")
    lines: list[str] = []
    for i, block in enumerate(blocks):
        where = f"blocks[{i}]"
        if not isinstance(block, dict) \
                or not isinstance(block.get("type"), str) \
                or not block["type"]:
            raise TriggerError(f"Slack {where} 不是带 type 的对象")
        kind = block["type"]
        if kind == "rich_text":
            lines.extend(_slack_rich_text_lines(block, where))
        elif kind == "section":
            text_obj, fields = block.get("text"), block.get("fields")
            if text_obj is None and fields is None:
                raise TriggerError(
                    f"Slack {where} section 缺 text/fields")
            if text_obj is not None:
                lines.append(_slack_text_obj(text_obj, f"{where}.text"))
            if fields is not None:
                if not isinstance(fields, list):
                    raise TriggerError(
                        f"Slack {where} section fields 不是列表")
                lines.extend(_slack_text_obj(f, f"{where}.fields[{j}]")
                             for j, f in enumerate(fields))
        elif kind == "header":
            lines.append(_slack_text_obj(block.get("text"),
                                         f"{where}.text"))
        elif kind == "context":
            elements = block.get("elements")
            if not isinstance(elements, list):
                raise TriggerError(
                    f"Slack {where} context 缺 elements 列表")
            parts = []
            for j, el in enumerate(elements):
                at = f"{where}.elements[{j}]"
                if not isinstance(el, dict) \
                        or not isinstance(el.get("type"), str):
                    raise TriggerError(f"Slack {at} 不是带 type 的对象")
                if el["type"] in ("mrkdwn", "plain_text"):
                    parts.append(_slack_text_obj(el, at))
                elif el["type"] == "image":
                    alt = el.get("alt_text")
                    if alt is not None and not isinstance(alt, str):
                        raise TriggerError(f"Slack {at} alt_text 不是字符串")
                    if alt:
                        parts.append(alt)
                # 未知 context 元素跳过不编造。
            if parts:
                lines.append(" ".join(parts))
        elif kind == "image":
            title, alt = block.get("title"), block.get("alt_text")
            if title is not None:
                lines.append(_slack_text_obj(title, f"{where}.title"))
            if alt is not None:
                if not isinstance(alt, str):
                    raise TriggerError(f"Slack {where} alt_text 不是字符串")
                if alt:
                    lines.append(alt)
        # divider/actions/input 等无任务文本与未知类型：跳过。
    return "\n".join(lines).strip("\n")


def _slack_attachment_str(att: dict, key: str, where: str) -> str:
    """attachment 文本字段取字符串：缺失/None 按无此字段，
    非字符串抛 TriggerError（与 blocks 文本字段同口径，
    不拿 repr 拼正文）。"""
    value = att.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TriggerError(
            f"Slack {where}.{key} 不是字符串，形状不符")
    return value


def extract_slack_attachments_text(attachments: object) -> str:
    """Slack attachments 附件列 → 纯文本正文（行间 \\n）。

    逐个附件提取 pretext/title/text/fields；attachment 内嵌
    blocks（Block Kit 附件形态）走 extract_slack_blocks_text
    且优先于该附件的结构化字段。`fallback` 是给不支持附件
    渲染的客户端的纯文本摘要，与 title/text 内容重复，只在
    该附件提取不到其它文本时才用。color/author/footer/ts
    等元数据不拼正文。已知形状坏掉（非列表、附件非对象、
    文本字段非字符串、fields 非列表/字段缺 title 与 value）
    抛 TriggerError 明确拒绝；空附件不产行。提取为空返回
    空串，由调用方决定回退 text 还是按正文为空拒绝。
    """
    if not isinstance(attachments, list):
        raise TriggerError(
            "Slack event attachments 不是列表，形状不符")
    lines: list[str] = []
    for i, att in enumerate(attachments):
        where = f"attachments[{i}]"
        if not isinstance(att, dict):
            raise TriggerError(f"Slack {where} 不是对象，形状不符")
        # 先把已知文本字段全部校验一遍：形状坏掉明确拒绝，
        # 不因内嵌 blocks 优先就静默忽略坏字段。
        pretext = _slack_attachment_str(att, "pretext", where)
        title = _slack_attachment_str(att, "title", where)
        title_link = _slack_attachment_str(att, "title_link", where)
        text = _slack_attachment_str(att, "text", where)
        fallback = _slack_attachment_str(att, "fallback", where)
        fields = att.get("fields")
        field_lines: list[str] = []
        if fields is not None:
            if not isinstance(fields, list):
                raise TriggerError(
                    f"Slack {where}.fields 不是列表，形状不符")
            for j, fld in enumerate(fields):
                at = f"{where}.fields[{j}]"
                if not isinstance(fld, dict):
                    raise TriggerError(
                        f"Slack {at} 不是对象，形状不符")
                f_title = _slack_attachment_str(fld, "title", at)
                f_value = _slack_attachment_str(fld, "value", at)
                short = fld.get("short")
                if short is not None and not isinstance(short, bool):
                    raise TriggerError(
                        f"Slack {at}.short 不是布尔，形状不符")
                if not f_title and not f_value:
                    raise TriggerError(
                        f"Slack {at} 缺 title 与 value，形状不符")
                field_lines.append(
                    f"{f_title}：{f_value}"
                    if f_title and f_value else f_title or f_value)
        att_lines: list[str] = []
        if att.get("blocks") is not None:
            blocks_text = extract_slack_blocks_text(att["blocks"])
            if blocks_text.strip():
                att_lines.extend(blocks_text.splitlines())
        if not att_lines:
            if pretext.strip():
                att_lines.append(pretext)
            if title.strip():
                att_lines.append(
                    f"{title} ({title_link})"
                    if title_link and title_link != title else title)
            if text.strip():
                att_lines.append(text)
            att_lines.extend(field_lines)
        if not att_lines and fallback.strip():
            att_lines.append(fallback)
        lines.extend(att_lines)
    return "\n".join(lines).strip("\n")


def platform_challenge(cfg: TriggerConfig, payload: dict) -> str | None:
    """Slack url_verification 应答：验签通过后调用，返回 challenge。

    不是 challenge 事件返回 None（继续正常归一化）；是
    url_verification 却缺 challenge 是形状坏掉，抛 TriggerError
    不拿空串糊弄 Slack 的端点验证。非 slack 源不认这个形状，
    返回 None 让归一化按形状不符拒绝。
    """
    if cfg.signature_scheme != "slack" or not isinstance(payload, dict):
        return None
    if payload.get("type") != "url_verification":
        return None
    challenge = payload.get("challenge")
    if not isinstance(challenge, str) or not challenge:
        raise TriggerError("Slack url_verification 缺 challenge 字符串")
    return challenge


def normalize_slack(cfg: TriggerConfig, payload: dict
                    ) -> NormalizedRequest | None:
    """Slack Events API 形状：event_callback + app_mention/message。

    受理哪类由 cfg.slack_events 开关决定（默认两类都受理）；
    关掉的类型过滤返回 None（gateway 202，filter_reason 明说）。
    幂等键 = event_id（Slack 重试同 id 去重）；标题取正文首行
    （剥掉 @机器人 前缀），正文保留原文。event 带 blocks 时
    正文取 blocks 富文本提取（优先于 text 兜底字段，纯 blocks
    无 text 也受理；blocks 形状坏掉明确拒绝，提取为空回退
    text）；event 带 attachments 时提取附件面文本，优先链
    blocks > attachments > text（纯 attachments 无 text 也
    受理，形状坏掉同样明确拒绝不静默忽略），
    meta.body_source 留痕来源。reply_to 不编造
    Slack URL（缺 workspace 域名拼不出真链接），留配置口径。
    """
    if not isinstance(payload, dict):
        raise TriggerError("slack payload 不是对象")
    if payload.get("type") == "url_verification":
        raise TriggerError(
            "Slack url_verification 不是任务事件，"
            "验签后走 platform_challenge 应答")
    if payload.get("type") != "event_callback":
        raise TriggerError(
            "slack payload 不是 event_callback 形状"
            f"（type={payload.get('type')!r}），拒绝按通用形状受理")
    event = payload.get("event")
    event_id = str(payload.get("event_id") or "")
    if not isinstance(event, dict) or not event_id:
        raise TriggerError("slack payload 缺 event 对象/event_id")
    event_type = str(event.get("type") or "")
    if event_type not in SLACK_EVENT_TYPES:
        return None
    if event_type not in cfg.slack_events:
        return None
    if event.get("bot_id") or \
            str(event.get("subtype") or "") not in _SLACK_MESSAGE_SUBTYPES:
        return None
    raw_text = event.get("text")
    if raw_text is not None and not isinstance(raw_text, str):
        raise TriggerError("Slack event text 不是字符串，形状不符")
    cleaned_text = _strip_slack_mention_prefix(raw_text or "")
    cleaned, body_source = cleaned_text, "text"
    attachments_text = ""
    if event.get("attachments") is not None:
        # attachments 形状坏掉在此抛错明确拒绝，不因有
        # blocks/text 兜底就静默忽略附件面（与 blocks 同口径）。
        attachments_text = _strip_slack_mention_prefix(
            extract_slack_attachments_text(event["attachments"]))
    if event.get("blocks") is not None:
        # blocks 形状坏掉在此抛错明确拒绝，不因有 text 兜底
        # 就静默忽略富文本面；提取只剩 @提及/为空才回退。
        blocks_text = extract_slack_blocks_text(event["blocks"])
        cleaned_blocks = _strip_slack_mention_prefix(blocks_text)
        if cleaned_blocks:
            cleaned, body_source = cleaned_blocks, "blocks"
    if body_source == "text" and attachments_text:
        # 优先链 blocks > attachments > text：blocks 提取
        # 为空时附件面优先于 text 兜底字段。
        cleaned, body_source = attachments_text, "attachments"
    if not cleaned:
        raise TriggerError(
            "Slack 事件正文为空（text/blocks/attachments "
            "只有 @提及或无文本），拼不出目标")
    user = str(event.get("user") or "")
    channel = str(event.get("channel") or "")
    title = cleaned.splitlines()[0].strip()[:120]
    return _request(
        cfg, goal=_compose_goal(title, cleaned, cfg.goal_template),
        event_key=event_id,
        note=f"Slack {event_type}"
             f"{f' {channel}' if channel else ''}"
             f"{f' by {user}' if user else ''}",
        meta={"platform": "slack", "event_type": event_type,
              "body_source": body_source,
              "team_id": str(payload.get("team_id") or ""),
              "channel": channel, "user": user,
              "ts": str(event.get("ts") or ""),
              "thread_ts": str(event.get("thread_ts") or "")})


def parse_slack_slash_form(raw: bytes) -> dict:
    """Slack slash command 的 form-encoded 原始字节 → 字段 dict。

    只做解码不做信任判断：验签必须先在原始字节上完成
    （v0 签名覆盖 form 原文），调用方顺序是验签 → 本函数 →
    normalize_slack_slash。同名字段取首个（Slack 不重复发）；
    非 UTF-8 字节明确报错，不用替换字符糊弄出半截字段。
    """
    try:
        text = (raw or b"").decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TriggerError(
            f"Slack slash form 不是 UTF-8：{exc}") from exc
    form: dict[str, str] = {}
    for key, value in parse_qsl(text, keep_blank_values=True):
        form.setdefault(key, value)
    return form


def _is_slash_form(payload: dict) -> bool:
    """form 字段 dict 与 Events API JSON 的分界：slash 带
    command + trigger_id/response_url，event_callback 没有
    顶层 command。验签已保证来源，形状分界只选归一化路径。"""
    return isinstance(payload, dict) and \
        str(payload.get("command") or "").startswith("/") and \
        bool(payload.get("trigger_id") or payload.get("response_url"))


def normalize_slack_slash(cfg: TriggerConfig, form: dict
                          ) -> NormalizedRequest | None:
    """Slack slash command 形状（form 字段，见 Slack 文档）：
    command/text/user_id/user_name/channel_id/channel_name/
    team_id/trigger_id/response_url。

    受理与否由 cfg.slack_slash_commands 白名单决定（默认空
    = 不受理）：未开启/命令不在白名单/空 text 是结构合法但
    不建任务，过滤返回 None（gateway ephemeral 明说，原因
    经 filter_reason）；缺 command/user_id/channel_id/
    trigger_id 是形状坏掉，抛 TriggerError。幂等键 =
    trigger_id（同一次调用重投去重）。`response_url` 不回发
    也不落账：不进 reply_to/meta/note（它带时效与凭证面，
    且本系统交付取回走 outbox/控制台，不往 Slack 回帖）；
    旧式 verification `token` 字段同样不读不用，鉴权只认
    v0 签名。标题取 text 首行，正文保留原文。
    """
    if not isinstance(form, dict):
        raise TriggerError("slack slash form 不是字段对象")
    command = str(form.get("command") or "").strip()
    user_id = str(form.get("user_id") or "").strip()
    channel_id = str(form.get("channel_id") or "").strip()
    trigger_id = str(form.get("trigger_id") or "").strip()
    if not command.startswith("/") or not user_id or not channel_id \
            or not trigger_id:
        raise TriggerError(
            "slack slash form 缺 command/user_id/channel_id/"
            "trigger_id，拒绝按通用形状受理")
    if command not in cfg.slack_slash_commands:
        return None
    text = str(form.get("text") or "").strip()
    if not text:
        return None
    user_name = str(form.get("user_name") or "").strip()
    channel_name = str(form.get("channel_name") or "").strip()
    title = text.splitlines()[0].strip()[:120]
    return _request(
        cfg, goal=_compose_goal(title, text, cfg.goal_template),
        event_key=trigger_id,
        note=f"Slack slash {command}"
             f"{f' #{channel_name}' if channel_name else ''}"
             f"{f' by {user_name or user_id}' if user_name or user_id else ''}",
        meta={"platform": "slack", "event_type": "slash_command",
              "command": command,
              "team_id": str(form.get("team_id") or ""),
              "channel_id": channel_id,
              "channel_name": channel_name,
              "user_id": user_id, "user_name": user_name})


def filter_reason(cfg: TriggerConfig, payload: dict | None) -> str:
    """过滤原因明说（gateway 202 note 用）；认不出返回空串，
    调用方走通用文案。只读 payload 不抛错：形状坏掉的事件
    归一化已抛 TriggerError（400），不会走到过滤口径。
    """
    if not isinstance(payload, dict):
        return ""
    if cfg.signature_scheme == "linear":
        obj_type = str(payload.get("type") or "")
        action = str(payload.get("action") or "")
        kind = obj_type.lower()
        if kind in LINEAR_EVENT_TYPES and kind not in cfg.linear_events:
            return (f"Linear {obj_type} 未在触发源 linear_events "
                    "中开启，已过滤，未建 topic")
        if action == "remove":
            return f"Linear {obj_type} remove 已过滤，未建 topic"
        if kind == "comment" and action == "update":
            return "Linear Comment update（编辑）已过滤，未建 topic"
        if kind == "document" and action == "update":
            return "Linear Document update（编辑）已过滤，未建 topic"
        if kind == "cycle" and action == "update":
            data = payload.get("data")
            completed = data.get("completedAt") \
                if isinstance(data, dict) else None
            if not completed:
                return ("Linear Cycle update 未完成（进度类更新）"
                        "已过滤，未建 topic")
            return ""
        if obj_type and kind not in LINEAR_EVENT_TYPES:
            return (f"Linear {obj_type} 不是受理的对象类型，"
                    "已过滤，未建 topic")
        return ""
    if cfg.signature_scheme == "github":
        event_type = str(payload.get("github_event") or "")
        if not event_type:
            for key in ("workflow_run", "release", "discussion"):
                if isinstance(payload.get(key), dict):
                    event_type = key
                    break
        if event_type in GITHUB_EVENT_TYPES and \
                event_type not in cfg.github_events:
            return (f"GitHub {event_type} 事件未在触发源 "
                    "github_events 中开启，已过滤，未建 topic")
        if event_type == "release" and \
                str(payload.get("action") or "") != "published":
            return (f"GitHub release "
                    f"{payload.get('action') or '未知'} 不是正式发布"
                    "（只受理 published），已过滤，未建 topic")
        if event_type == "discussion" and \
                str(payload.get("action") or "") != "created":
            return (f"GitHub discussion "
                    f"{payload.get('action') or '未知'} 不是新建"
                    "（只受理 created），已过滤，未建 topic")
        if event_type == "workflow_run":
            run = payload.get("workflow_run")
            run = run if isinstance(run, dict) else {}
            action = str(payload.get("action") or "")
            conclusion = str(run.get("conclusion") or "")
            if action != "completed":
                return (f"GitHub workflow_run {action or '未知'} "
                        "未完成，已过滤，未建 topic")
            if conclusion not in WORKFLOW_FAILURE_CONCLUSIONS:
                return (f"GitHub workflow_run 结论 "
                        f"{conclusion or '未知'} 不是失败，"
                        "已过滤，未建 topic")
        if event_type and event_type not in GITHUB_EVENT_TYPES:
            return (f"GitHub {event_type} 不是受理的事件类型，"
                    "已过滤，未建 topic")
        return ""
    if cfg.signature_scheme != "slack":
        return ""
    if _is_slash_form(payload):
        command = str(payload.get("command") or "").strip()
        if not cfg.slack_slash_commands:
            return (f"Slack slash command {command} 未开启：触发源 "
                    "未声明 slack_slash_commands 白名单，已过滤，"
                    "未建 topic")
        if command not in cfg.slack_slash_commands:
            return (f"Slack slash command {command} 不在触发源 "
                    "slack_slash_commands 白名单中，已过滤，"
                    "未建 topic")
        if not str(payload.get("text") or "").strip():
            return (f"用法：{command} <任务描述>（text 为空，"
                    "未建 topic）")
        return ""
    event = payload.get("event")
    if not isinstance(event, dict):
        return ""
    event_type = str(event.get("type") or "")
    if event_type in SLACK_EVENT_TYPES and \
            event_type not in cfg.slack_events:
        return (f"Slack {event_type} 事件未在触发源 slack_events "
                "中开启，已过滤，未建 topic")
    if event_type and event_type not in SLACK_EVENT_TYPES:
        return f"Slack {event_type} 不是受理的事件类型，已过滤，未建 topic"
    if event.get("bot_id") or \
            str(event.get("subtype") or "") not in _SLACK_MESSAGE_SUBTYPES:
        return "Slack bot/编辑类消息已过滤，未建 topic"
    return ""


def _linear_opt_str(data: dict, key: str, label: str) -> str:
    """Linear 可选字符串字段：缺失/None 写空串，有值必须是
    字符串——类型不对是形状坏掉，明确拒绝，不拿 repr 拼正文。"""
    value = data.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TriggerError(f"linear {label} data.{key} 不是字符串")
    return value


def _linear_opt_obj(data: dict, key: str, label: str) -> dict:
    """Linear 可选嵌套对象（team/project/creator）：缺失/None
    写空 dict，有值必须是对象，形状坏掉明确拒绝。"""
    value = data.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise TriggerError(f"linear {label} data.{key} 不是对象")
    return value


def normalize_linear(cfg: TriggerConfig, payload: dict
                     ) -> NormalizedRequest | None:
    """Linear webhook 形状：{action, type, data, webhookTimestamp}。

    受理类型由 cfg.linear_events 开关决定（默认只开 issue，
    comment/project/cycle/document 配置开启才受理）；remove、
    未开启类型与未知类型（Initiative 等）是结构合法但不建
    任务，过滤返回 None。Comment/Document 只受理 create
    （编辑不是新任务）；Issue/Project 受理 create/update；
    Cycle 受理 create 与带 completedAt 的 update（进度类
    update 高频触发，过滤防噪音）。幂等键投递 id 优先
    （gateway 注入 Linear-Delivery），否则
    data.id+action+updatedAt（同状态重放去重，对象更新后
    可再触发）。
    """
    if not isinstance(payload, dict):
        raise TriggerError("linear payload 不是对象")
    action = str(payload.get("action") or "")
    obj_type = str(payload.get("type") or "")
    data = payload.get("data")
    if action not in ("create", "update", "remove") or not obj_type \
            or not isinstance(data, dict):
        raise TriggerError(
            "linear payload 缺 action(create/update/remove)/type/data，"
            "拒绝按通用形状受理")
    kind = obj_type.lower()
    if kind not in LINEAR_EVENT_TYPES or kind not in cfg.linear_events \
            or action == "remove":
        return None
    if kind in ("comment", "document") and action != "create":
        return None
    if kind == "cycle" and action == "update" \
            and not data.get("completedAt"):
        return None
    obj_id = str(data.get("id") or "")
    delivery = str(payload.get("delivery_id") or "")
    stamp = str(data.get("updatedAt") or data.get("createdAt") or "")
    event_key = delivery or f"{obj_id}:{action}:{stamp}"
    if kind == "comment":
        body = str(data.get("body") or "").strip()
        if not obj_id or not body:
            raise TriggerError("linear Comment 缺 data.id/data.body")
        issue = data.get("issue") \
            if isinstance(data.get("issue"), dict) else {}
        identifier = str(issue.get("identifier") or "")
        issue_title = str(issue.get("title") or "")
        title = (f"Linear 评论 {identifier}：{issue_title}"
                 if identifier or issue_title else "Linear 新评论")
        user = data.get("user") if isinstance(data.get("user"), dict) \
            else {}
        return _request(
            cfg,
            goal=_compose_goal(title, body, cfg.goal_template),
            event_key=event_key,
            note=f"Linear comment {identifier or obj_id} {action}",
            reply_to=str(issue.get("url") or payload.get("url") or ""),
            meta={"platform": "linear", "action": action,
                  "type": obj_type, "identifier": identifier,
                  "issue_id": str(data.get("issueId")
                                  or issue.get("id") or ""),
                  "user": str(user.get("name") or "")})
    if kind == "project":
        name = str(data.get("name") or "")
        if not obj_id or not name:
            raise TriggerError("linear Project 缺 data.id/data.name")
        state = data.get("state")
        if isinstance(state, dict):
            state_name = str(state.get("name") or "")
        elif isinstance(data.get("status"), dict):
            state_name = str(data["status"].get("name") or "")
        else:
            state_name = str(state or "")
        return _request(
            cfg,
            goal=_compose_goal(name, str(data.get("description") or ""),
                               cfg.goal_template),
            event_key=event_key,
            note=f"Linear project {name} {action}",
            reply_to=str(data.get("url") or payload.get("url") or ""),
            meta={"platform": "linear", "action": action,
                  "type": obj_type, "state": state_name})
    if kind == "cycle":
        name = _linear_opt_str(data, "name", "Cycle").strip()
        number = data.get("number")
        if number is not None and (isinstance(number, bool)
                                   or not isinstance(number, int)
                                   or number <= 0):
            raise TriggerError("linear Cycle data.number 不是正整数")
        starts = _linear_opt_str(data, "startsAt", "Cycle").strip()
        ends = _linear_opt_str(data, "endsAt", "Cycle").strip()
        completed = _linear_opt_str(
            data, "completedAt", "Cycle").strip()
        if not obj_id or not starts or not ends \
                or (not name and number is None):
            raise TriggerError(
                "linear Cycle 缺 data.id/data.startsAt/data.endsAt，"
                "或 name 与 number 都没有")
        team = _linear_opt_obj(data, "team", "Cycle")
        team_label = _linear_opt_str(team, "key", "Cycle.team") \
            or _linear_opt_str(team, "name", "Cycle.team")
        if name and number is not None:
            title = f"Linear Cycle {number}：{name}"
        elif name:
            title = f"Linear Cycle：{name}"
        else:
            title = f"Linear Cycle {number}"
        lines = [_linear_opt_str(data, "description", "Cycle").strip(),
                 f"周期：{starts} → {ends}"]
        if team_label:
            lines.append(f"团队：{team_label}")
        if completed:
            lines.append(f"已完成：{completed}")
        return _request(
            cfg,
            goal=_compose_goal(title, "\n".join(
                line for line in lines if line), cfg.goal_template),
            event_key=event_key,
            note=f"Linear cycle {number if number is not None else obj_id}"
                 f" {action}",
            reply_to=_linear_opt_str(data, "url", "Cycle")
            or str(payload.get("url") or ""),
            meta={"platform": "linear", "action": action,
                  "type": obj_type, "number": number, "name": name,
                  "starts_at": starts, "ends_at": ends,
                  "completed_at": completed, "team": team_label})
    if kind == "document":
        title = _linear_opt_str(data, "title", "Document").strip()
        if not obj_id or not title:
            raise TriggerError("linear Document 缺 data.id/data.title")
        content = _linear_opt_str(data, "content", "Document")
        project = _linear_opt_obj(data, "project", "Document")
        project_name = _linear_opt_str(
            project, "name", "Document.project").strip()
        creator = _linear_opt_obj(data, "creator", "Document")
        body = content.strip()
        if project_name:
            body = (f"{body}\n\n所属项目：{project_name}"
                    if body else f"所属项目：{project_name}")
        return _request(
            cfg,
            goal=_compose_goal(title, body, cfg.goal_template),
            event_key=event_key,
            note=f"Linear document {title} {action}",
            reply_to=_linear_opt_str(data, "url", "Document")
            or _linear_opt_str(project, "url", "Document.project")
            or str(payload.get("url") or ""),
            meta={"platform": "linear", "action": action,
                  "type": obj_type,
                  "project_id": _linear_opt_str(
                      data, "projectId", "Document")
                  or _linear_opt_str(project, "id", "Document.project"),
                  "project": project_name,
                  "creator": _linear_opt_str(
                      creator, "name", "Document.creator"),
                  "slug_id": _linear_opt_str(
                      data, "slugId", "Document")})
    title = str(data.get("title") or "")
    if not obj_id or not title:
        raise TriggerError("linear Issue 缺 data.id/data.title")
    identifier = str(data.get("identifier") or "")
    state = data.get("state") if isinstance(data.get("state"), dict) else {}
    team = data.get("team") if isinstance(data.get("team"), dict) else {}
    return _request(
        cfg,
        goal=_compose_goal(title, str(data.get("description") or ""),
                           cfg.goal_template),
        event_key=event_key,
        note=f"Linear issue {identifier or obj_id} {action}",
        reply_to=str(data.get("url") or payload.get("url") or ""),
        meta={"platform": "linear", "action": action, "type": obj_type,
              "identifier": identifier,
              "state": str(state.get("name") or ""),
              "team": str(team.get("key") or team.get("name") or "")})


def _github_opt_str(obj: dict, key: str, label: str) -> str:
    """GitHub 可选字符串字段：缺失/None 写空串，有值必须是
    字符串，否则形状从严拒绝（不拿 repr 拼正文）。"""
    value = obj.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise TriggerError(f"github {label} 必须是字符串，收到 {value!r}")
    return value


def _github_login(obj: dict, key: str, label: str) -> str:
    """GitHub user/author 对象取 login：缺失写空串，有值必须
    是对象且 login 是字符串。"""
    who = obj.get(key)
    if who is None:
        return ""
    if not isinstance(who, dict):
        raise TriggerError(f"github {label} 必须是对象，收到 {who!r}")
    return _github_opt_str(who, "login", f"{label}.login")


def normalize_github_event(cfg: TriggerConfig, payload: dict
                           ) -> NormalizedRequest | None:
    """GitHub webhook 形状（kind=webhook + scheme=github）。

    事件类型优先认 gateway 注入的 X-GitHub-Event 头
    （payload["github_event"]），没有就按形状推断
    （issue/pull_request/push/workflow_run/release/
    discussion/ping）。受理类型由 cfg.github_events 开关决定
    （默认 issues/pull_request/push，workflow_run/release/
    discussion 配置开启才受理）：issues 复用 github_issue
    口径含 action/label 过滤、pull_request action 过
    cfg.actions、push 删分支过滤、workflow_run 只受理
    completed + 失败结论（CI 变红才是任务，成功/取消/进行中
    过滤）、release 只受理 published、discussion 只受理
    created；ping、未开启类型与其余已知事件类型过滤返回
    None；形状认不出来抛错，通用 {id,title,body} 喂给
    github 源明确拒绝。
    """
    if not isinstance(payload, dict):
        raise TriggerError("github payload 不是对象")
    event_type = str(payload.get("github_event") or "")
    if not event_type:
        if isinstance(payload.get("issue"), dict):
            event_type = "issues"
        elif isinstance(payload.get("pull_request"), dict):
            event_type = "pull_request"
        elif isinstance(payload.get("workflow_run"), dict):
            event_type = "workflow_run"
        elif isinstance(payload.get("release"), dict):
            event_type = "release"
        elif isinstance(payload.get("discussion"), dict):
            event_type = "discussion"
        elif "ref" in payload and "commits" in payload:
            event_type = "push"
        elif "zen" in payload and "hook_id" in payload:
            event_type = "ping"
        else:
            raise TriggerError(
                "github payload 认不出事件形状（缺 X-GitHub-Event "
                "且无 issue/pull_request/push/workflow_run/"
                "release/discussion 字段），拒绝按通用形状受理")
    if event_type == "ping":
        return None
    if event_type in GITHUB_EVENT_TYPES and \
            event_type not in cfg.github_events:
        return None
    if event_type == "issues":
        return normalize_github_issue(cfg, payload)
    repo = str((payload.get("repository") or {}).get("full_name") or "")
    delivery = str(payload.get("delivery_id") or "")
    if event_type == "pull_request":
        pr = payload.get("pull_request")
        if not isinstance(pr, dict):
            raise TriggerError("github pull_request 事件缺 pull_request 对象")
        action = str(payload.get("action") or "")
        if cfg.actions and action not in cfg.actions:
            return None
        number = pr.get("number") or payload.get("number")
        if not repo or number is None:
            raise TriggerError(
                "github pull_request 缺 repository.full_name/number")
        user = str((pr.get("user") or {}).get("login") or "")
        return _request(
            cfg,
            goal=_compose_goal(str(pr.get("title") or ""),
                               str(pr.get("body") or ""),
                               cfg.goal_template),
            event_key=delivery or (
                f"{repo}#pr{number}:{action}:{pr.get('updated_at') or ''}"),
            note=f"GitHub PR {repo}#{number} {action}"
                 f"{f' by {user}' if user else ''}",
            reply_to=str(pr.get("html_url") or ""),
            meta={"platform": "github", "event_type": event_type,
                  "repo": repo, "number": number, "action": action})
    if event_type == "push":
        if not repo or not str(payload.get("ref") or ""):
            raise TriggerError("github push 缺 repository.full_name/ref")
        if payload.get("deleted"):
            return None
        head = payload.get("head_commit") \
            if isinstance(payload.get("head_commit"), dict) else {}
        commits = [c for c in (payload.get("commits") or [])
                   if isinstance(c, dict)]
        messages = [str(c.get("message") or "").strip()
                    for c in commits]
        messages = [m for m in messages if m]
        ref = str(payload.get("ref") or "")
        title = (str(head.get("message") or "").strip().splitlines()
                 or [f"push {ref}"])[0][:120]
        after = str(payload.get("after") or "")
        if not delivery and not after:
            raise TriggerError("github push 缺 delivery id/after，无法幂等")
        pusher = str((payload.get("pusher") or {}).get("name") or "")
        return _request(
            cfg,
            goal=_compose_goal(title, "\n\n".join(messages),
                               cfg.goal_template),
            event_key=delivery or f"{repo}:{ref}:{after}",
            note=f"GitHub push {repo} {ref}"
                 f"{f' by {pusher}' if pusher else ''}",
            reply_to=str(head.get("url") or payload.get("compare") or ""),
            meta={"platform": "github", "event_type": event_type,
                  "repo": repo, "ref": ref, "after": after,
                  "commits": len(commits)})
    if event_type == "workflow_run":
        run = payload.get("workflow_run")
        if not isinstance(run, dict):
            raise TriggerError(
                "github workflow_run 事件缺 workflow_run 对象")
        action = str(payload.get("action") or "")
        conclusion = str(run.get("conclusion") or "")
        if action != "completed" or \
                conclusion not in WORKFLOW_FAILURE_CONCLUSIONS:
            return None
        run_id = run.get("id")
        workflow = payload.get("workflow") \
            if isinstance(payload.get("workflow"), dict) else {}
        name = str(run.get("name") or workflow.get("name") or "")
        if not repo or run_id is None or not name:
            raise TriggerError(
                "github workflow_run 缺 repository.full_name/"
                "workflow_run.id/name")
        branch = str(run.get("head_branch") or "")
        sha = str(run.get("head_sha") or "")
        attempt = run.get("run_attempt")
        actor = str((run.get("actor") or {}).get("login") or "")
        body_lines = [f"workflow {name} 在 {repo}"
                      f"{f' 的 {branch} 分支' if branch else ''}"
                      f"运行失败（结论 {conclusion}），定位并修复。"]
        if sha:
            body_lines.append(f"head_sha: {sha}")
        if run.get("event"):
            body_lines.append(f"触发事件: {run['event']}")
        return _request(
            cfg,
            goal=_compose_goal(
                f"CI 失败：{name}"
                f"{f'（{branch}）' if branch else ''}",
                "\n".join(body_lines), cfg.goal_template),
            event_key=delivery or (
                f"{repo}:workflow_run:{run_id}:"
                f"{attempt if attempt is not None else run.get('updated_at') or ''}"),
            note=f"GitHub workflow_run {repo} {name} {conclusion}"
                 f"{f' by {actor}' if actor else ''}",
            reply_to=str(run.get("html_url") or ""),
            meta={"platform": "github", "event_type": event_type,
                  "repo": repo, "run_id": run_id, "workflow": name,
                  "branch": branch, "head_sha": sha,
                  "conclusion": conclusion,
                  "run_attempt": attempt})
    if event_type == "release":
        action = str(payload.get("action") or "")
        if action != "published":
            # created 是草稿落账、prereleased/released/edited/
            # deleted 都不是正式发布：过滤，不验形状。
            return None
        rel = payload.get("release")
        if not isinstance(rel, dict):
            raise TriggerError("github release 事件缺 release 对象")
        rel_id = rel.get("id")
        tag = _github_opt_str(rel, "tag_name", "release.tag_name")
        if not repo or rel_id is None or \
                isinstance(rel_id, bool) or not tag.strip():
            raise TriggerError(
                "github release 缺 repository.full_name/"
                "release.id/tag_name")
        draft = rel.get("draft")
        prerelease = rel.get("prerelease")
        for flag, label in ((draft, "draft"),
                            (prerelease, "prerelease")):
            if flag is not None and not isinstance(flag, bool):
                raise TriggerError(
                    f"github release.{label} 必须是布尔，收到 {flag!r}")
        if draft:
            raise TriggerError(
                "github release action=published 却 draft=true，"
                "形状自相矛盾，明确拒绝")
        name = _github_opt_str(rel, "name", "release.name").strip()
        body = _github_opt_str(rel, "body", "release.body")
        author = _github_login(rel, "author", "release.author")
        target = _github_opt_str(rel, "target_commitish",
                                 "release.target_commitish")
        published_at = _github_opt_str(rel, "published_at",
                                       "release.published_at")
        lines = [f"{repo} 发布 {tag}"
                 f"{'（预发布）' if prerelease else ''}"
                 f"{f'，目标 {target}' if target else ''}。"]
        if body.strip():
            lines.append(body.strip())
        return _request(
            cfg,
            goal=_compose_goal(f"发布：{name or tag}",
                               "\n\n".join(lines), cfg.goal_template),
            event_key=delivery or (
                f"{repo}:release:{rel_id}:"
                f"{published_at or action}"),
            note=f"GitHub release {repo} {tag} {action}"
                 f"{f' by {author}' if author else ''}",
            reply_to=_github_opt_str(rel, "html_url",
                                     "release.html_url"),
            meta={"platform": "github", "event_type": event_type,
                  "repo": repo, "release_id": rel_id, "tag": tag,
                  "name": name, "action": action,
                  "prerelease": bool(prerelease),
                  "target_commitish": target,
                  "published_at": published_at})
    if event_type == "discussion":
        action = str(payload.get("action") or "")
        if action != "created":
            # 编辑/删除/答复标记不是新任务：过滤，不验形状。
            return None
        disc = payload.get("discussion")
        if not isinstance(disc, dict):
            raise TriggerError(
                "github discussion 事件缺 discussion 对象")
        number = disc.get("number")
        disc_id = disc.get("id")
        title = _github_opt_str(disc, "title",
                                "discussion.title").strip()
        if not repo or not title or \
                (number is None and disc_id is None) or \
                isinstance(number, bool) or \
                isinstance(disc_id, bool):
            raise TriggerError(
                "github discussion 缺 repository.full_name/"
                "discussion.number 与 id/title")
        body = _github_opt_str(disc, "body", "discussion.body")
        author = _github_login(disc, "user", "discussion.user")
        category = disc.get("category")
        cat_name = cat_slug = ""
        if category is not None:
            if not isinstance(category, dict):
                raise TriggerError(
                    f"github discussion.category 必须是对象，"
                    f"收到 {category!r}")
            cat_name = _github_opt_str(category, "name",
                                       "discussion.category.name")
            cat_slug = _github_opt_str(category, "slug",
                                       "discussion.category.slug")
        lines = [f"{repo} 新讨论"
                 f"{f'（{cat_name}）' if cat_name else ''}：{title}"]
        if body.strip():
            lines.append(body.strip())
        return _request(
            cfg,
            goal=_compose_goal(f"讨论：{title}",
                               "\n\n".join(lines), cfg.goal_template),
            event_key=delivery or (
                f"{repo}:discussion:"
                f"{number if number is not None else disc_id}:created"),
            note=f"GitHub discussion {repo}"
                 f"{f'#{number}' if number is not None else ''} "
                 f"{action}{f' by {author}' if author else ''}",
            reply_to=_github_opt_str(disc, "html_url",
                                     "discussion.html_url"),
            meta={"platform": "github", "event_type": event_type,
                  "repo": repo, "number": number,
                  "discussion_id": disc_id, "action": action,
                  "category": cat_name, "category_slug": cat_slug})
    # 已知事件类型但本触发面不处理：过滤明说，不误受理也不报错
    # （GitHub 对非 2xx 会标记投递失败并重试，过滤走 202）。
    return None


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
    """按 kind 分发归一化；webhook 再按 signature_scheme 选平台
    形状（空 = 通用形状旧口径）。file_drop 不走这里
    （用 scan_file_drop 批量）。"""
    if cfg.kind == WEBHOOK:
        if cfg.signature_scheme == "slack":
            if _is_slash_form(payload or {}):
                return normalize_slack_slash(cfg, payload or {})
            return normalize_slack(cfg, payload or {})
        if cfg.signature_scheme == "linear":
            return normalize_linear(cfg, payload or {})
        if cfg.signature_scheme == "github":
            return normalize_github_event(cfg, payload or {})
        return normalize_webhook(cfg, payload or {})
    if cfg.kind == SCHEDULE:
        return normalize_schedule(cfg, payload)
    if cfg.kind == GITHUB_ISSUE:
        return normalize_github_issue(cfg, payload or {})
    raise TriggerError(f"{cfg.kind} 触发源用 scan_file_drop 批量扫描，不走单事件归一化")


# ── webhook 签名 ───────────────────────────────────────────────────


def _hmac_hex(secret: str, data: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), data,
                    hashlib.sha256).hexdigest()


def verify_webhook_signature(cfg: TriggerConfig, body: bytes,
                             signature: str, *, timestamp: str = "",
                             now: float | None = None) -> bool:
    """HMAC-SHA256 验签，按 cfg.signature_scheme 分变体。

    未配 secret_env 且未声明 scheme → True（配置显式选择不验）；
    其余一切缺失/形状不符/时间窗外 → False（fail-closed），
    密钥只从环境变量读。`timestamp` 是 Slack 的
    X-Slack-Request-Timestamp 原始头值；`now` 为 epoch 秒
    （测试注入，缺省真实时钟）。各变体头形状从严：
    github 只要 `sha256=<hex>`、slack 只要 `v0=<hex>`、
    linear 只要裸 hex——形状对不上说明对面不是声明的平台，
    不跨变体兜底认。
    """
    if not cfg.secret_env and not cfg.signature_scheme:
        return True
    secret = os.environ.get(cfg.secret_env, "") if cfg.secret_env else ""
    sig = str(signature or "").strip()
    raw = body or b""
    if not secret or not sig:
        return False
    scheme = cfg.signature_scheme
    if scheme == "github":
        if not sig.lower().startswith("sha256="):
            return False
        return hmac.compare_digest(_hmac_hex(secret, raw),
                                   sig[7:].lower())
    if scheme == "slack":
        ts = str(timestamp or "").strip()
        if not sig.startswith("v0=") or not ts.isdigit():
            return False
        moment = time.time() if now is None else now
        if abs(moment - int(ts)) > SLACK_REPLAY_WINDOW_S:
            return False
        base = b"v0:" + ts.encode("ascii") + b":" + raw
        return hmac.compare_digest(_hmac_hex(secret, base),
                                   sig[3:].lower())
    if scheme == "linear":
        if not hmac.compare_digest(_hmac_hex(secret, raw), sig.lower()):
            return False
        # 防重放：签名覆盖 body，webhookTimestamp 在签名内不可伪造；
        # 缺字段/非数值说明不是 Linear 形状，fail-closed。
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return False
        sent_ms = payload.get("webhookTimestamp") \
            if isinstance(payload, dict) else None
        if isinstance(sent_ms, bool) or \
                not isinstance(sent_ms, (int, float)):
            return False
        moment = time.time() if now is None else now
        return abs(moment * 1000 - sent_ms) <= LINEAR_REPLAY_WINDOW_S * 1000
    # 通用口径（旧行为）：认 sha256= 前缀与裸 hex。
    if sig.lower().startswith("sha256="):
        sig = sig[7:]
    return hmac.compare_digest(_hmac_hex(secret, raw), sig.lower())


# ── 接线：走现有外部 intake ────────────────────────────────────────


def dispatch(req: NormalizedRequest, *, store=None):
    """把归一化请求交给现有外部入口受理（api.submit）。

    闸门/配额/幂等/打标签/抢占全在那条管线里；本函数只做字段映射。
    返回 api.SubmitResult（ok/topic/created/error）。
    裸 dispatch 不落受理账本：账本记的是 triggers 触发面的
    dispatch_event/dispatch_file_drop 结果，a2a 等调用方借
    本函数受理有自己的账本，不混记。
    """
    from agent_stack.gateways.external import api as EXT_API
    return EXT_API.submit(req.goal, submitted_by=req.submitted_by,
                          note=req.note, request_id=req.request_id,
                          reply_to=req.reply_to, store=store)


#: 账本事件标签的 action 白名单：标签只认已知词表，外部
#: payload 的任意字符串不进账本（防账本被投递方灌词表）。
_LEDGER_ACTIONS = ("create", "update", "remove", "opened",
                   "reopened", "closed", "edited", "published",
                   "created", "completed")


def _ledger_event_label(cfg: TriggerConfig,
                        payload: dict | None) -> str:
    """账本事件标签（白名单词表派生，不抄 payload 自由文本）。

    平台类型在合法域内才写类型名，action 在白名单内才拼；
    认不出写平台面通称——标签是给计数分组用的，不是原文存档。
    """
    if cfg.kind == SCHEDULE:
        return "schedule"
    if cfg.kind == FILE_DROP:
        return "file_drop"
    data = payload if isinstance(payload, dict) else {}
    action = str(data.get("action") or "")
    suffix = f":{action}" if action in _LEDGER_ACTIONS else ""
    if cfg.kind == GITHUB_ISSUE:
        return f"issues{suffix}"
    scheme = cfg.signature_scheme
    if scheme == "slack":
        if _is_slash_form(data):
            command = str(data.get("command") or "").strip()
            return f"slash:{command}" \
                if command in cfg.slack_slash_commands \
                else "slash_command"
        event = data.get("event")
        etype = str(event.get("type") or "") \
            if isinstance(event, dict) else ""
        return etype if etype in SLACK_EVENT_TYPES else "slack_event"
    if scheme == "linear":
        kind = str(data.get("type") or "").lower()
        return f"{kind}{suffix}" if kind in LINEAR_EVENT_TYPES \
            else "linear_event"
    if scheme == "github":
        etype = str(data.get("github_event") or "")
        if not etype:
            for key in ("workflow_run", "release", "discussion",
                        "issue", "pull_request"):
                if isinstance(data.get(key), dict):
                    etype = {"issue": "issues"}.get(key, key)
                    break
        return f"{etype}{suffix}" if etype in GITHUB_EVENT_TYPES \
            else "github_event"
    return "webhook"


def record_ledger_outcome(cfg: TriggerConfig, *, outcome: str,
                          reason_code: str, reason: str = "",
                          payload: dict | None = None,
                          req: NormalizedRequest | None = None,
                          result=None) -> dict | None:
    """把一次 dispatch 结果落受理账本（trigger_ledger 口径）。

    dispatch_event/dispatch_file_drop 内部全结果调用；gateway
    验签预检拒绝（不进 dispatch_event）也调这里，保证已知源
    的拒绝不漏账。账本关闭返回 None；写失败抛 OSError 由
    调用方明说（gateway 500 让对面重试，幂等键兜底）。
    """
    return LEDGER.record_dispatch(
        trigger=cfg.name, kind=cfg.kind, scheme=cfg.signature_scheme,
        outcome=outcome, reason_code=reason_code, reason=reason,
        request_id=req.request_id if req else None,
        topic=(result.topic if result is not None and result.topic
               else None),
        created=(bool(result.created)
                 if result is not None and result.ok else None),
        event=_ledger_event_label(cfg, payload))


def record_entry_outcome(name: str, *, outcome: str,
                         reason: str = "",
                         cfg: TriggerConfig | None = None
                         ) -> dict | None:
    """把一次 gateway 入口层结果落受理账本（第三十六批）。

    outcome 只认 trigger_ledger.ENTRY_OUTCOMES（未知触发源/
    配置坏/challenge 应答），与 dispatch 三态分开计数。
    cfg 给了就带 kind/scheme（challenge 与非 HTTP 类源打
    HTTP 路由时是已知事实）；未知源/配置坏时 cfg 为 None，
    kind/scheme 写空不编造。event 只写白名单标签，不抄
    payload（challenge 值、正文都不进账本）。账本关闭
    返回 None；写失败抛 OSError 由 gateway 明说 500。
    """
    return LEDGER.record_entry(
        trigger=name, outcome=outcome, reason=reason,
        kind=cfg.kind if cfg else "",
        scheme=cfg.signature_scheme if cfg else "",
        event="url_verification" if outcome == "challenge"
        else "gateway_entry")


def _record_submit_result(cfg: TriggerConfig,
                          payload: dict | None,
                          req: NormalizedRequest, result) -> None:
    """受理结果落账：ok 分 created/duplicate，not ok 是
    intake 闸门/配额拒绝（submit_rejected，原因带 error 原话
    脱敏截断）。"""
    if result.ok:
        record_ledger_outcome(
            cfg, outcome="accepted",
            reason_code="created" if result.created else "duplicate",
            reason="已受理并新建 topic" if result.created
            else "幂等重放，落回已有 topic，未重复建",
            payload=payload, req=req, result=result)
    else:
        record_ledger_outcome(
            cfg, outcome="rejected", reason_code="submit_rejected",
            reason=result.error or "intake 拒绝受理（无 error 原话）",
            payload=payload, req=req, result=result)


def dispatch_event(cfg: TriggerConfig, payload: dict | None = None, *,
                   body: bytes = b"", signature: str = "",
                   timestamp: str = "", now: float | None = None,
                   store=None):
    """单事件全流程：验签（webhook/github）→ 归一化 → 受理。

    返回 (NormalizedRequest|None, SubmitResult|None)：过滤掉的事件
    （如不受理的 issue action）两者皆 None；验签失败抛 TriggerError。
    Slack 变体须带 timestamp 头原值；注意 body 必须是原始字节，
    缺省时用 payload 重序列化只对通用口径成立（平台签名覆盖
    原始字节，重序列化必然对不上，fail-closed 拒绝）。

    每个结果落受理账本（第三十四批）：受理 created/duplicate、
    过滤 filtered（原因 filter_reason 明说）、验签/形状拒绝
    signature/invalid、intake 拒绝 submit_rejected、未预期
    异常 error 后原样抛出。账本写失败抛 OSError（受理已建
    topic 时对面重试靠幂等键落回，不重复建账）。
    """
    if cfg.kind in (WEBHOOK, GITHUB_ISSUE) and \
            (cfg.secret_env or cfg.signature_scheme):
        raw = body or json.dumps(payload or {}, ensure_ascii=False,
                                 sort_keys=True).encode("utf-8")
        if not verify_webhook_signature(cfg, raw, signature,
                                        timestamp=timestamp, now=now):
            record_ledger_outcome(
                cfg, outcome="rejected", reason_code="signature",
                reason="webhook 签名校验失败，拒绝受理",
                payload=payload)
            raise TriggerError(f"触发源 {cfg.name!r} webhook 签名校验失败，拒绝受理")
    try:
        req = normalize(cfg, payload)
    except TriggerError as exc:
        record_ledger_outcome(
            cfg, outcome="rejected", reason_code="invalid",
            reason=str(exc), payload=payload)
        raise
    except Exception as exc:  # noqa: BLE001
        record_ledger_outcome(
            cfg, outcome="rejected", reason_code="error",
            reason=f"{type(exc).__name__}: {exc}", payload=payload)
        raise
    if req is None:
        record_ledger_outcome(
            cfg, outcome="filtered", reason_code="filtered",
            reason=filter_reason(cfg, payload)
            or "事件已收到但被触发源过滤规则排除，未建 topic",
            payload=payload)
        return None, None
    try:
        result = dispatch(req, store=store)
    except Exception as exc:  # noqa: BLE001
        record_ledger_outcome(
            cfg, outcome="rejected", reason_code="error",
            reason=f"{type(exc).__name__}: {exc}",
            payload=payload, req=req)
        raise
    _record_submit_result(cfg, payload, req, result)
    return req, result


def dispatch_file_drop(cfg: TriggerConfig, *, store=None) -> list[tuple]:
    """扫描并逐个受理文件投递；配了 archive_dir 且受理成功才归档移动
    （受理失败的文件留在原地等下轮，不静默吞掉）。

    逐文件结果落受理账本（同 dispatch_event 口径）；扫描形状
    坏掉（.json 非法）记 rejected/invalid 后原样抛出。账本
    写失败在归档前抛 OSError：文件留在原地，下轮重扫靠
    幂等键落回同一 topic 再归档，不重复建账。
    """
    try:
        reqs = scan_file_drop(cfg)
    except TriggerError as exc:
        record_ledger_outcome(
            cfg, outcome="rejected", reason_code="invalid",
            reason=str(exc))
        raise
    except Exception as exc:  # noqa: BLE001
        record_ledger_outcome(
            cfg, outcome="rejected", reason_code="error",
            reason=f"{type(exc).__name__}: {exc}")
        raise
    results = []
    for req in reqs:
        try:
            result = dispatch(req, store=store)
        except Exception as exc:  # noqa: BLE001
            record_ledger_outcome(
                cfg, outcome="rejected", reason_code="error",
                reason=f"{type(exc).__name__}: {exc}", req=req)
            raise
        results.append((req, result))
        _record_submit_result(cfg, None, req, result)
        if result.ok and cfg.archive_dir:
            src = Path(req.meta["path"])
            dst_dir = Path(cfg.archive_dir).expanduser()
            dst_dir.mkdir(parents=True, exist_ok=True)
            src.replace(dst_dir / src.name)
    return results


__all__ = ["WEBHOOK", "SCHEDULE", "GITHUB_ISSUE", "FILE_DROP", "KINDS",
           "SIGNATURE_SCHEMES", "SIGNATURE_HEADERS",
           "SLACK_REPLAY_WINDOW_S", "LINEAR_REPLAY_WINDOW_S",
           "SLACK_EVENT_TYPES", "LINEAR_EVENT_TYPES",
           "LINEAR_DEFAULT_EVENTS", "GITHUB_EVENT_TYPES",
           "GITHUB_DEFAULT_EVENTS", "WORKFLOW_FAILURE_CONCLUSIONS",
           "filter_reason",
           "TriggerError", "TriggerConfig", "NormalizedRequest",
           "load_triggers", "normalize", "normalize_webhook",
           "normalize_schedule", "normalize_github_issue",
           "normalize_slack", "normalize_slack_slash",
           "parse_slack_slash_form", "normalize_linear",
           "normalize_github_event", "platform_challenge",
           "extract_slack_blocks_text",
           "extract_slack_attachments_text",
           "scan_file_drop",
           "is_due", "verify_webhook_signature", "dispatch",
           "dispatch_event", "dispatch_file_drop",
           "record_ledger_outcome", "record_entry_outcome"]
