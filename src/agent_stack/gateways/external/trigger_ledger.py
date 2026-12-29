"""trigger_ledger —— triggers 受理账本面（第三十四批）。

每次 triggers dispatch（`triggers.dispatch_event` /
`dispatch_file_drop`，含 gateway 验签拒绝）与 gateway
入口层结果（第三十六批：未知触发源/触发配置坏/Slack
challenge 应答，单独 ENTRY_OUTCOMES 词表不混进 dispatch
三态）把结果只追加进
`~/life/trigger-dispatch-events.jsonl` 一行：受理 / 过滤 /
拒绝 + 原因 + 幂等键，供控制台投影与 swarm doctor 读计数。
此前触发面只有 topic 来源标签与泵状态两个事后痕迹：被过滤/
被拒绝的事件（签名不对、平台类型未开启、形状坏掉、配额
拒绝）不建 topic 就无处可查，部署时「事件到底进来没有、
为什么没建 topic」答不出来。本账本补的就是这条流水。

纪律：
  · **只追加不改写**：一行一次 dispatch 尝试；同事件重投
    （平台重试）是新的一行（受理行 created=false 明说幂等
    落回），计数口径是「尝试数」不是「事件数」，读面明示。
  · **脱敏不存正文**：只留触发源名/kind/scheme、事件标签
    （白名单词表）、结果三态、原因码、脱敏截断的原因文本、
    幂等键、topic 指纹（topic 名由目标文本派生、含标题/
    正文片段，只存 sha256 前 16 位指纹不存原名；定位 topic
    用幂等键查 intake/topic 来源标签）。goal/body/note/meta/
    原始 payload 一律
    不进账本——正文在 topic 与转录里，账本不做第二份副本，
    也不给外部文本开新的落盘面。原因文本过 obslog.redact
    （错误消息可能带密钥形状）并截断。
  · **读不到写 null 不写 0**：账本不存在 = 从未 dispatch，
    计数 0 是数过的事实；账本读不出来（权限/是目录）汇总
    写 error + 计数 null，不冒充空账本；坏行计数跳过，
    不静默当没发生。扫描尾部有界，truncated 时计数只覆盖
    窗口，读面明说。
  · **写失败明确抛错不静默丢账**：append 失败抛 OSError，
    调用方（gateway 500 / 泵 errors）据此让对面重试——受理
    已建 topic 时重试靠幂等键落回同一 topic 不重复建账，
    过滤/拒绝重试是新尝试新行。静默吞掉写失败会让计数
    在不知不觉中少计，比明确失败更坏。
  · **入口层单独词表**：未知触发源（404，含非 HTTP 类源
    打 HTTP 路由）/触发配置坏（500）/challenge 应答（200，
    验签通过后才记，challenge 值本身不进账本）用
    ENTRY_OUTCOMES 三值，reason_code 同名；不冒充
    rejected/filtered——challenge 是握手成功不是拒绝，
    未知源是探测/指错端点不是事件被拒，配置坏是服务端
    故障不是事件问题。汇总 by_outcome 六键补零（和 =
    count），另给 by_entry_outcome/entry_count/
    dispatch_count 分开读。入口行不带正文/幂等键/topic
    （归一化没发生，写 null 是事实）；未知源名是 URL
    原文，脱敏截断后落账（探测面可见性正是目的）。
    gateway 鉴权层（401/403/415 内容类型）与 body 解析
    失败在进 triggers 路由前，不进本账本。
  · **可关**：`AGENT_STACK_TRIGGER_LEDGER=off` 显式关闭落账
    （入口层同开关，关时入口响应逐字节不变）
    （dispatch 行为回到接线前）；设为路径则账本落该路径；
    不设落 `~/life/trigger-dispatch-events.jsonl`
    （AGENT_STACK_HOME 优先，与 a2a push 账本同口径）。
    关闭时读面计数写 null + disabled 明示，不写 0 冒充
    「没有 dispatch 过」。
  · 并发：gateway 与 supervisor 泵是两个进程，append 模式
    单次 write 一行（POSIX O_APPEND 小行写入不交错的通
    常口径，与 a2a push 账本同纪律，不另加锁文件）。
  · **轮转（第三十七批，与 a2a push 账本共用
    ledger_rotation）**：写前按行数/字节阈值把现役段
    归档、保留最近 N 段（默认 10000 行/8 MiB/留 3 段，
    `AGENT_STACK_LEDGER_ROTATION=off` 关闭，阈值 env 见
    ledger_rotation 模块头）；轮转失败不丢新行（新行写回
    现役段，返回行 rotation.rotation_error 明说，落账行
    本身不带轮转字段）。读面跨保留段拼行，total_lines
    是保留段内总行数（被清理段不覆盖），段数与轮转配置
    随汇总给出，计数覆盖范围明说。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

from agent_stack.gateways.external import ledger_rotation as ROT
from agent_stack.ports.obslog import redact

LEDGER_ENV = "AGENT_STACK_TRIGGER_LEDGER"
#: dispatch 结果三态词表（读面补零计数、坏行判定的单一事实源）。
OUTCOMES = ("accepted", "filtered", "rejected")
#: gateway 入口层结果词表（第三十六批）：与 dispatch 三态
#: 分开，不混计数口径。unknown_trigger=未知/非 HTTP 类源
#: 打 triggers 路由，config_error=触发配置读不了，
#: challenge=Slack url_verification 验签后应答。
ENTRY_OUTCOMES = ("unknown_trigger", "config_error", "challenge")
#: 全部合法 outcome（扫描坏行判定用）。
ALL_OUTCOMES = OUTCOMES + ENTRY_OUTCOMES
#: 原因码词表：created/duplicate 是受理两形，filtered 是
#: 结构合法不受理，signature/invalid 是验签与形状拒绝，
#: submit_rejected 是 intake 闸门/配额拒绝，error 是未预期
#: 异常；入口三码与 ENTRY_OUTCOMES 同名一一对应。
REASON_CODES = ("created", "duplicate", "filtered", "signature",
                "invalid", "submit_rejected", "error") + ENTRY_OUTCOMES
MAX_REASON_CHARS = 400
_MAX_FIELD_CHARS = 300
_DISABLED_WORDS = ("off", "none", "disabled")


def _env_value(env: dict | None) -> str:
    source = os.environ if env is None else env
    return str(source.get(LEDGER_ENV) or "").strip()


def ledger_disabled(env: dict | None = None) -> bool:
    """账本是否被显式关闭（env=off/none/disabled）。"""
    return _env_value(env).lower() in _DISABLED_WORDS


def ledger_path(path: Path | str | None = None,
                env: dict | None = None) -> Path | None:
    """账本路径：显式 path 优先；env=off 返回 None（已关闭）；
    env=路径用该路径；否则 ~/life/trigger-dispatch-events.jsonl
    （AGENT_STACK_HOME 优先于 HOME，与 a2a push 账本同口径；
    env 注入且没给 home 时返回 None 表示无从定位——doctor
    注入 env 不许偷读真账本，调用方据此写 null）。"""
    if path:
        return Path(path).expanduser()
    raw = _env_value(env)
    if raw.lower() in _DISABLED_WORDS:
        return None
    if raw:
        return Path(raw).expanduser()
    source = os.environ if env is None else env
    home = str(source.get("AGENT_STACK_HOME") or "").strip() \
        or str(source.get("HOME") or "").strip()
    if not home:
        if env is not None:
            return None
        home = str(Path.home())
    return Path(home) / "life" / "trigger-dispatch-events.jsonl"


def _clean(value, limit: int = _MAX_FIELD_CHARS) -> str:
    return redact(str(value or ""))[:limit]


def record_dispatch(*, trigger: str, kind: str, scheme: str = "",
                    outcome: str, reason_code: str, reason: str = "",
                    request_id: str | None = None,
                    topic: str | None = None,
                    created: bool | None = None, event: str = "",
                    path: Path | str | None = None,
                    env: dict | None = None,
                    at: str | None = None) -> dict | None:
    """append 一行 dispatch 结果。关闭时返回 None 不写文件。

    outcome/reason_code 不在词表、入口 outcome 与入口原因码
    不一一对应（或 dispatch outcome 带入口原因码）、trigger
    为空是调用方 bug，当场 ValueError 不落坏账。写失败抛
    OSError 不静默丢账（见模块头）。返回落账行（脱敏后形状）。
    """
    if outcome not in ALL_OUTCOMES:
        raise ValueError(f"账本 outcome 不在词表：{outcome!r}")
    if reason_code not in REASON_CODES:
        raise ValueError(f"账本 reason_code 不在词表：{reason_code!r}")
    if (outcome in ENTRY_OUTCOMES) != (reason_code in ENTRY_OUTCOMES) \
            or (outcome in ENTRY_OUTCOMES
                and reason_code != outcome):
        raise ValueError(
            f"账本入口 outcome/reason_code 须同名对应："
            f"{outcome!r}/{reason_code!r}")
    if not str(trigger or "").strip():
        raise ValueError("账本行缺 trigger 名，拒绝落无主账")
    target = ledger_path(path, env)
    if target is None:
        return None
    row = {
        "at": at or time.strftime("%Y-%m-%d %H:%M:%S"),
        "trigger": _clean(trigger, 120),
        "kind": _clean(kind, 40),
        "scheme": _clean(scheme, 40),
        "event": _clean(event, 80),
        "outcome": outcome,
        "reason_code": reason_code,
        "reason": _clean(reason, MAX_REASON_CHARS),
        # 幂等键/topic 读不到写 null 不写空串冒充有值：过滤/
        # 验签拒绝时归一化没产出 request_id，这是事实。
        "request_id": _clean(request_id) if request_id else None,
        "topic_ref": (hashlib.sha256(
            str(topic).encode("utf-8")).hexdigest()[:16]
            if topic else None),
        "created": created if isinstance(created, bool) else None,
    }
    info = ROT.append_ledger_line(
        target, json.dumps(row, ensure_ascii=False), env=env)
    # 轮转信息只进返回值不落账：落账行形状不变，调用方/
    # 测试据此看本轮是否轮转、轮转是否失败（不丢新行）。
    return {**row, "rotation": info}


def record_entry(*, trigger: str, outcome: str, reason: str = "",
                 kind: str = "", scheme: str = "", event: str = "",
                 path: Path | str | None = None,
                 env: dict | None = None,
                 at: str | None = None) -> dict | None:
    """append 一行 gateway 入口层结果（ENTRY_OUTCOMES）。

    开关/路径/脱敏/写失败口径与 record_dispatch 完全一致
    （同一账本同一 env）。入口行无幂等键/topic/created
    （归一化没发生，写 null）；event 只许白名单标签
    （gateway_entry/url_verification），不抄 payload。
    outcome 不在入口词表当场 ValueError。
    """
    if outcome not in ENTRY_OUTCOMES:
        raise ValueError(f"账本入口 outcome 不在词表：{outcome!r}")
    return record_dispatch(
        trigger=trigger, kind=kind, scheme=scheme, outcome=outcome,
        reason_code=outcome, reason=reason, event=event,
        path=path, env=env, at=at)


def scan_trigger_ledger(*, path: Path | str | None = None,
                        env: dict | None = None,
                        scan_limit: int = 2000) -> dict:
    """扫账本尾部 scan_limit 行：有效行/坏行数/是否截断。

    读面共用（控制台投影 + doctor），一处解析不漂移。账本
    关闭或路径无从定位时 disabled=True、exists=None（计数
    无从谈起，调用方写 null）；账本不存在 exists=False、
    rows 空（从未 dispatch，数过的事实）；读不出来抛
    OSError 由调用方明说，不冒充空账本。坏行（非 JSON/非
    对象/outcome 不在词表/缺 trigger）计数跳过。rows 按
    账本顺序（旧→新）。第三十七批起跨轮转保留段拼行
    （归档旧→新 + 现役）：total_lines 是保留段内总行数，
    被清理段不覆盖；segments/archive_segments/rotation
    随结果给出，计数覆盖范围明说。现役段不存在但有归档
    段时 exists=True、行从归档段读。
    """
    target = ledger_path(path, env)
    if target is None:
        return {"disabled": True, "path": None, "exists": None,
                "rows": [], "bad_rows": 0, "total_lines": 0,
                "truncated": False, "segments": None,
                "archive_segments": None,
                "rotation": ROT.rotation_state(None, env)}
    read = ROT.read_ledger_lines(target)
    if not read["exists"]:
        return {"disabled": False, "path": str(target),
                "exists": False, "rows": [], "bad_rows": 0,
                "total_lines": 0, "truncated": False,
                "segments": 0, "archive_segments": 0,
                "rotation": ROT.rotation_state(target, env)}
    lines = read["lines"]
    window = lines[-max(1, int(scan_limit)):]
    rows: list[dict] = []
    bad = 0
    for line in window:
        try:
            row = json.loads(line)
        except ValueError:  # noqa: swallow（坏行计数跳过，读面不因一行坏账全砖）
            bad += 1
            continue
        if not isinstance(row, dict) \
                or row.get("outcome") not in ALL_OUTCOMES \
                or not str(row.get("trigger") or "").strip():
            bad += 1
            continue
        rows.append(row)
    return {"disabled": False, "path": str(target), "exists": True,
            "rows": rows, "bad_rows": bad,
            "total_lines": len(lines),
            "truncated": len(lines) > len(window),
            "segments": read["segments"],
            "archive_segments": read["archive_segments"],
            "rotation": ROT.rotation_state(target, env)}


_LEDGER_SOURCE = ("trigger-dispatch-events.jsonl 受理账本"
                  "（gateways.external.trigger_ledger）")


def _ledger_error_summary(exc: OSError, path, env) -> dict:
    """扫描读失败时的错误摘要：计数一律 None，不冒充空账本。"""
    target = ledger_path(path, env)
    return {"disabled": False,
            "path": str(target) if target else None,
            "exists": None, "count": None, "bad_rows": None,
            "total_lines": None, "truncated": None,
            "by_outcome": None, "by_entry_outcome": None,
            "entry_count": None, "dispatch_count": None,
            "by_reason_code": None,
            "by_trigger": None, "by_trigger_truncated": None,
            "recent": None, "latest_at": None,
            "segments": None, "archive_segments": None,
            "rotation": ROT.rotation_state(target, env),
            "error": f"{type(exc).__name__}: {exc}",
            "source": _LEDGER_SOURCE}


def _ledger_disabled_summary(env) -> dict:
    """账本被禁用时的摘要：path 为 None、错误为空串。"""
    return {"disabled": True, "path": None, "exists": None,
            "count": None, "bad_rows": None,
            "total_lines": None, "truncated": None,
            "by_outcome": None, "by_entry_outcome": None,
            "entry_count": None, "dispatch_count": None,
            "by_reason_code": None,
            "by_trigger": None, "by_trigger_truncated": None,
            "recent": None, "latest_at": None, "error": "",
            "segments": None, "archive_segments": None,
            "rotation": ROT.rotation_state(None, env),
            "source": _LEDGER_SOURCE}


def _accumulate_trigger_rows(rows: list[dict]):
    """逐行累计 outcome/reason 计数与每个 trigger 的最新状态。"""
    by_outcome = {o: 0 for o in ALL_OUTCOMES}
    by_reason: dict[str, int] = {}
    triggers: dict[str, dict] = {}
    for idx, r in enumerate(rows):
        outcome = str(r.get("outcome") or "")
        by_outcome[outcome] = by_outcome.get(outcome, 0) + 1
        code = str(r.get("reason_code") or "") or "(未知)"
        by_reason[code] = by_reason.get(code, 0) + 1
        name = str(r.get("trigger") or "")
        t = triggers.setdefault(name, {
            "trigger": name, "total": 0,
            **{o: 0 for o in ALL_OUTCOMES},
            "latest_at": "", "latest_outcome": "",
            "latest_reason_code": "", "_last_idx": idx})
        t["total"] += 1
        t[outcome] = t.get(outcome, 0) + 1
        t["latest_at"] = str(r.get("at") or "")
        t["latest_outcome"] = outcome
        t["latest_reason_code"] = str(r.get("reason_code") or "")
        t["_last_idx"] = idx
    return by_outcome, by_reason, triggers


def _trigger_summary_map(triggers: dict[str, dict], max_triggers: int) -> dict:
    """按最近活动降序、封顶 max_triggers，并去掉内部下划线字段。"""
    ordered = sorted(triggers.values(), key=lambda t: -t["_last_idx"])
    by_trigger = {}
    for t in ordered[:max(1, int(max_triggers))]:
        by_trigger[t["trigger"]] = {k: v for k, v in t.items()
                                    if not k.startswith("_")}
    return by_trigger


def _recent_ledger_rows(rows: list[dict], recent: int) -> list[dict]:
    """取最近 recent 条账本行的脱敏展示字段（created 仅保留 bool）。"""
    return [{
        "at": str(r.get("at") or ""),
        "trigger": str(r.get("trigger") or ""),
        "kind": str(r.get("kind") or ""),
        "scheme": str(r.get("scheme") or ""),
        "event": str(r.get("event") or ""),
        "outcome": str(r.get("outcome") or ""),
        "reason_code": str(r.get("reason_code") or ""),
        "reason": str(r.get("reason") or "")[:MAX_REASON_CHARS],
        "request_id": r.get("request_id"),
        "topic_ref": r.get("topic_ref"),
        "created": r.get("created")
        if isinstance(r.get("created"), bool) else None,
    } for r in rows[-max(1, int(recent)):]]


def ledger_summary(*, path: Path | str | None = None,
                   env: dict | None = None, scan_limit: int = 2000,
                   recent: int = 10, max_triggers: int = 50) -> dict:
    """账本计数汇总（控制台/doctor 共用形状）。

    count 是窗口内全部行（dispatch + 入口层），
    dispatch_count/entry_count 分开给，by_outcome 六键
    补零（dispatch 三态 + 入口三态，和 = count），
    by_entry_outcome 只入口三键。count/by_outcome/
    by_trigger 均为扫描窗口内真数；窗口
    截断（truncated）明说，不把抽样说全量。关闭/读不出时
    计数一律 None + disabled/error 明示，不写 0。by_outcome
    按词表补零（零是真数过的）；by_trigger 按最近活动降序
    封顶 max_triggers，封顶明说 by_trigger_truncated。
    recent 只给账本行本身的字段（落账时已脱敏、不含正文）。
    """
    try:
        scan = scan_trigger_ledger(path=path, env=env,
                                   scan_limit=scan_limit)
    except OSError as exc:  # noqa: swallow（读不出来是报告内容，计数写 null 不冒充空账本）
        return _ledger_error_summary(exc, path, env)
    if scan["disabled"]:
        return _ledger_disabled_summary(env)
    rows = scan["rows"]
    by_outcome, by_reason, triggers = _accumulate_trigger_rows(rows)
    by_trigger = _trigger_summary_map(triggers, max_triggers)
    recent_rows = _recent_ledger_rows(rows, recent)
    return {
        "disabled": False, "path": scan["path"],
        "exists": scan["exists"], "count": len(rows),
        "bad_rows": scan["bad_rows"],
        "total_lines": scan["total_lines"],
        "truncated": scan["truncated"], "error": "",
        "by_outcome": by_outcome,
        "by_entry_outcome": {o: by_outcome[o]
                             for o in ENTRY_OUTCOMES},
        "entry_count": sum(by_outcome[o] for o in ENTRY_OUTCOMES),
        "dispatch_count": sum(by_outcome[o] for o in OUTCOMES),
        "by_reason_code": by_reason,
        "by_trigger": by_trigger,
        "by_trigger_truncated": len(triggers) > len(by_trigger),
        "recent": recent_rows,
        "segments": scan["segments"],
        "archive_segments": scan["archive_segments"],
        "rotation": scan["rotation"],
        "latest_at": (str(rows[-1].get("at") or "") or None)
        if rows else None,
        "source": _LEDGER_SOURCE,
    }


__all__ = ["LEDGER_ENV", "OUTCOMES", "ENTRY_OUTCOMES",
           "ALL_OUTCOMES", "REASON_CODES",
           "MAX_REASON_CHARS", "ledger_disabled", "ledger_path",
           "record_dispatch", "record_entry", "scan_trigger_ledger",
           "ledger_summary"]
