"""a2a_push —— A2A push notification 回调接收面（第十八批）。

方向说清：A2A push 是**远端 server 主动回调 client 给的 webhook**
（client 发任务时带 pushNotificationConfig.url，server 在状态变化时
POST Task/status-update/artifact-update 到该 URL）。本模块是接收侧：
gateway 路由 `POST /v1/a2a/push` 把回调归一化进账本
（`~/life/a2a-push-events.jsonl`，只追加），供巡检/控制台读；
它**不**自动建 topic、不推进任何 unit——远端推什么进来都只是
一条留痕事件，要不要据此行动由上层显式决定（与 triggers 受理
管线分开，避免外部回调直接驱动内部推进）。

纪律：
  · 鉴权在 gateway 入口（Host/Origin 守卫 + token/回环，与全部
    路由同口径），本模块只做形状校验与落账；回调方须带
    Authorization: Bearer <gateway token>（send_task 的
    push token_env 正是给这个用的）。
  · 形状从严：认 Task / status-update / artifact-update / message
    四种 A2A 形状（可带 JSON-RPC envelope）；缺 task 标识或
    认不出 kind 当场报错，不把垃圾写进账本冒充事件。
  · 文本过 obslog.redact 再落账（远端文本可能带密钥形状）；
    原始载荷不整包存（有界：只留归一化字段）。
  · 幂等：event_id = 归一化关键字段的 sha256；同事件重放
    （server 重试回调是常态）账本里已有同 id 时返回 duplicate
    不重复 append。
  · **轮转（第三十七批，与 trigger 受理账本共用
    ledger_rotation）**：写前按行数/字节阈值归档现役段、
    保留最近 N 段（默认 10000 行/8 MiB/留 3 段，
    `AGENT_STACK_LEDGER_ROTATION=off` 关闭）；轮转失败不丢
    新事件（写回现役段，返回行 rotation.rotation_error
    明说，落账行本身不带轮转字段）。判重与读面跨保留段：
    事件被轮转进归档段后重放仍判 duplicate（只扫现役段
    会漏判重复落账）；被清理段（超保留数）里的事件重放
    会重新落账——保留窗口即判重窗口，读面段数明说。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from pathlib import Path

from agent_stack.gateways.external import ledger_rotation as ROT
from agent_stack.ports.obslog import redact
from agent_stack.store.jsonio import atomic_json, read_json_object as _read_json_object

LEDGER_ENV = "AGENT_STACK_A2A_PUSH_LEDGER"
#: 本机已发出 A2A taskId 归属账本（JSON）。默认放在 stack home/life。
SENT_TASKS_ENV = "AGENT_STACK_A2A_SENT_TASKS"
#: 显式 taskId 白名单（逗号分隔）；设置后只接受名单内 taskId。
ALLOWED_TASKS_ENV = "AGENT_STACK_A2A_PUSH_ALLOWED_TASK_IDS"
#: 网关是否强制 taskId 归属校验。默认只在存在本机发送账本/显式名单时
#: 强制；测试可设 off 保留旧的纯形状回调语义。
REQUIRE_OWNERSHIP_ENV = "AGENT_STACK_A2A_PUSH_REQUIRE_TASK_OWNERSHIP"
#: supervisor 巡检读账本给轮询互斥提示的开关（第十九批，默认关）。
HINTS_ENV = "AGENT_STACK_A2A_PUSH_HINTS"
_TERMINAL_STATES = frozenset({
    "completed", "failed", "canceled", "cancelled", "rejected",
    "input-required", "auth-required"})
MAX_TEXT_CHARS = 4000


class A2APushError(ValueError):
    """回调形状/鉴权/归属非法：gateway 按 status_code 映射，不落账。"""

    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.status_code = int(status_code)


def _text(value) -> str:
    return str(value or "").strip()


def _parts_text(parts) -> list[str]:
    out = []
    if isinstance(parts, list):
        for p in parts:
            if isinstance(p, dict) and _text(p.get("text")) \
                    and p.get("kind") in (None, "text"):
                out.append(str(p["text"]))
    return out


def ledger_path(path: Path | str | None = None) -> Path:
    if path:
        return Path(path)
    env = os.environ.get(LEDGER_ENV, "").strip()
    if env:
        return Path(env)
    home = Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
    return home / "life" / "a2a-push-events.jsonl"


def _extract_status_update(body: dict) -> tuple[str, str, str, bool]:
    status = body.get("status")
    if not isinstance(status, dict) or not _text(status.get("state")):
        raise A2APushError("status-update 缺 status.state，拒绝猜状态")
    state = _text(status["state"])
    msg = status.get("message")
    text = "\n".join(_parts_text(msg.get("parts"))) \
        if isinstance(msg, dict) else ""
    final = body.get("final") is True or state in _TERMINAL_STATES
    return state, text, "", final


def _extract_artifact_update(body: dict) -> tuple[str, str, str, bool]:
    artifact = body.get("artifact")
    if not isinstance(artifact, dict):
        raise A2APushError("artifact-update 缺 artifact 对象")
    artifact_id = _text(artifact.get("artifactId"))
    text = "".join(_parts_text(artifact.get("parts")))
    final = body.get("final") is True
    return "", text, artifact_id, final


def _extract_message(body: dict) -> tuple[str, str, str, bool]:
    text = "\n".join(_parts_text(body.get("parts")))
    return "completed", text, "", True


def _collect_task_texts(body: dict, status: dict) -> list[str]:
    texts: list[str] = []
    artifacts = body.get("artifacts")
    if isinstance(artifacts, list):
        for a in artifacts:
            if isinstance(a, dict):
                texts.extend(_parts_text(a.get("parts")))
    if not texts:
        msg = status.get("message")
        if isinstance(msg, dict):
            texts.extend(_parts_text(msg.get("parts")))
    return texts


def _extract_task(body: dict) -> tuple[str, str, str, bool]:
    status = body["status"]
    if not _text(status.get("state")):
        raise A2APushError("task 回调缺 status.state，拒绝猜状态")
    state = _text(status["state"])
    text = "\n".join(_collect_task_texts(body, status))
    final = state in _TERMINAL_STATES
    return state, text, "", final


def _extract_push_fields(body: dict, kind: str):
    """按四种已知形状解析正文，返回 (kind, state, text, artifact_id, final)。"""
    if kind == "status-update" or (not kind and isinstance(
            body.get("status"), dict) and _text(body.get("taskId"))):
        kind = "status-update"
        state, text, artifact_id, final = _extract_status_update(body)
    elif kind == "artifact-update":
        state, text, artifact_id, final = _extract_artifact_update(body)
    elif kind == "message" or (not kind and "parts" in body):
        kind = "message"
        state, text, artifact_id, final = _extract_message(body)
    elif kind in ("task", "") and isinstance(body.get("status"), dict):
        kind = "task"
        state, text, artifact_id, final = _extract_task(body)
    else:
        raise A2APushError(
            f"push 回调 kind={kind or '(缺失)'} 不认识，拒绝落账猜形状")
    return kind, state, text, artifact_id, final


def _canonical_kind(kind: str, body: dict) -> str:
    """A2A v1.0 camelCase 事件名归一为历史 hyphen 名；旧名继续接受。"""
    raw = _text(kind)
    lowered = raw.lower().replace("_", "-")
    aliases = {
        "statusupdate": "status-update",
        "artifactupdate": "artifact-update",
        "status-update": "status-update",
        "artifact-update": "artifact-update",
        "message": "message",
        "task": "task",
    }
    if lowered in aliases:
        return aliases[lowered]
    # 没有 kind 时，v1.0 可能把事件体放在 statusUpdate/artifactUpdate。
    if isinstance(body.get("statusUpdate"), dict):
        return "status-update"
    if isinstance(body.get("artifactUpdate"), dict):
        return "artifact-update"
    return raw


def _flatten_v1_event(body: dict) -> dict:
    """展开 A2A v1.0 的 statusUpdate/artifactUpdate 嵌套事件体。

    顶层 taskId/contextId 优先；嵌套对象只补事件负载，不覆盖外层
    归属字段。旧形状（kind + 顶层 status/artifact）原样通过。
    """
    flattened = dict(body)
    for alias in ("statusUpdate", "artifactUpdate"):
        nested = body.get(alias)
        if isinstance(nested, dict):
            merged = dict(nested)
            for key in ("taskId", "contextId", "id"):
                if key in body and key not in merged:
                    merged[key] = body[key]
            flattened.update(merged)
            flattened.setdefault("kind", alias)
    return flattened


def normalize_push_event(payload: dict) -> dict:
    """一条 push 回调 → 归一化账本行（不含 received_at/event_id）。

    认四种形状（含 A2A v1.0 的 ``statusUpdate``/``artifactUpdate``
    与旧 ``status-update``/``artifact-update``）；JSON-RPC envelope
    （{jsonrpc,result:{...}}）先剥。缺 task 标识、status 无 state、
    kind 不认识 → A2APushError。
    """
    if not isinstance(payload, dict):
        raise A2APushError("push 回调不是 JSON 对象")
    body = payload
    if isinstance(payload.get("result"), dict) \
            and _text(payload.get("jsonrpc")):
        body = payload["result"]
    body = _flatten_v1_event(body)
    kind = _canonical_kind(body.get("kind"), body)
    task_id = _text(body.get("taskId")) or _text(body.get("id"))
    context_id = _text(body.get("contextId"))
    kind, state, text, artifact_id, final = _extract_push_fields(body, kind)
    if not task_id:
        raise A2APushError("push 回调缺 taskId/id，拒绝落无主事件")
    text = redact(text)[:MAX_TEXT_CHARS]
    return {"kind": kind, "task_id": task_id, "context_id": context_id,
            "state": state, "text": text, "artifact_id": artifact_id,
            "final": final}


def _credential_digest(value: str) -> str:
    return hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()


def sent_task_registry_path(path: Path | str | None = None) -> Path:
    if path:
        return Path(path)
    env = os.environ.get(SENT_TASKS_ENV, "").strip()
    if env:
        return Path(env)
    home = Path(os.environ.get("AGENT_STACK_HOME") or Path.home())
    return home / "life" / "a2a-sent-tasks.json"


def load_sent_tasks(path: Path | str | None = None) -> dict:
    """读本机已发 taskId 归属账本；损坏/不存在按空账本处理。

    账本只存 URL、创建时间和凭据哈希，绝不存 push token 明文。
    """
    target = sent_task_registry_path(path)
    data = _read_json_object(target)
    if not isinstance(data, dict) or (
            not data and target.exists() and target.stat().st_size > 2):
        # 注册表损坏按空处理 = 归属/凭据校验整体失效（fail-open）。
        # 损坏必须 fail-closed 抛错，运维修文件后恢复。
        raise A2APushError(
            "A2A sent-tasks 注册表损坏，拒绝按空账本放行回调",
            status_code=500)
    tasks = data.get("tasks")
    if isinstance(tasks, dict):
        data = tasks
    return {str(k): v for k, v in data.items()
            if isinstance(k, str) and isinstance(v, dict)}


def record_sent_task(task_id: str, *, push_config: dict | None = None,
                     credential: str = "", path: Path | str | None = None,
                     created_at: float | None = None) -> dict:
    """记录一次本机已成功发出的 A2A taskId 归属。

    只在 send_task 拿到远端 task id 后调用；网络失败/无 id 不写。
    凭据仅以 SHA-256 哈希留存，供回调侧常量时间比对。
    """
    task_id = _text(task_id)
    if not task_id:
        return {}
    config = push_config if isinstance(push_config, dict) else {}
    auth = config.get("authentication")
    schemes: list[str] = []
    if isinstance(auth, dict):
        raw_schemes = auth.get("schemes")
        if isinstance(raw_schemes, str):
            schemes = [raw_schemes]
        elif isinstance(raw_schemes, list):
            schemes = [_text(x) for x in raw_schemes if _text(x)]
    digest = _credential_digest(credential) if credential else ""
    if not digest and isinstance(auth, dict):
        candidate = auth.get("credentials") or auth.get("token")
        if isinstance(candidate, str) and candidate:
            digest = _credential_digest(candidate)
    target = sent_task_registry_path(path)
    tasks = load_sent_tasks(target)
    tasks[task_id] = {
        "created_at": float(created_at if created_at is not None
                            else time.time()),
        "url": _text(config.get("url"))[:500],
        "credential_sha256": digest,
        "authentication_schemes": schemes,
    }
    # 有界保留：异常情况下也不让归属账本无限增长。
    if len(tasks) > 5000:
        for old_id in sorted(
                tasks, key=lambda x: float(
                    tasks[x].get("created_at") or 0.0))[:-5000]:
            tasks.pop(old_id, None)
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_json(target, tasks, indent=1, sort_keys=True,
                trailing_newline=True)
    return tasks[task_id]


def _env_truthy(name: str, env: dict | None = None) -> bool:
    values = os.environ if env is None else env
    return str(values.get(name, "")).strip().lower() in (
        "1", "true", "on", "yes", "y")


def _env_bool(name: str, env: dict | None = None) -> bool | None:
    values = os.environ if env is None else env
    raw = values.get(name)
    if raw is None or not str(raw).strip():
        return None
    return str(raw).strip().lower() in ("1", "true", "on", "yes", "y")


def allowed_task_ids(*, explicit: list[str] | set[str] | None = None,
                     path: Path | str | None = None,
                     env: dict | None = None) -> set[str]:
    """合并显式白名单、环境变量名单和本机发送账本中的 taskId。"""
    values = os.environ if env is None else env
    allowed = {_text(x) for x in (explicit or []) if _text(x)}
    raw_env = _text(values.get(ALLOWED_TASKS_ENV))
    if raw_env:
        allowed.update(x.strip() for x in raw_env.split(",") if x.strip())
    allowed.update(load_sent_tasks(path).keys())
    return allowed


def _incoming_credentials(body: dict, auth_header: str = "") -> list[str]:
    candidates: list[str] = []
    header = str(auth_header or "")
    if header.lower().startswith("bearer "):
        token = header[7:].strip()
        if token:
            candidates.append(token)
    auth = body.get("authentication")
    if isinstance(auth, dict):
        for key in ("credentials", "token", "credential"):
            value = auth.get(key)
            if isinstance(value, str) and value:
                candidates.append(value)
    for key in ("token", "pushToken", "credentials"):
        value = body.get(key)
        if isinstance(value, str) and value:
            candidates.append(value)
    return candidates


def verify_push_authentication(body: dict, *, auth_header: str = "",
                               expected: str | dict | None = None) -> bool:
    """校验回调凭据。

    ``expected`` 可以是明文 token（仅测试/显式配置）、SHA-256 哈希，
    或 ``{"credential_sha256": ..., "schemes": [...]}``。没有期望凭据
    时不在这里拒绝（网关入口的全局 bearer/回环校验仍生效）。
    """
    if expected is None or expected == "":
        return True
    if isinstance(expected, dict):
        digest = _text(expected.get("credential_sha256")
                       or expected.get("sha256"))
        schemes = expected.get("schemes") or []
        if isinstance(schemes, str):
            schemes = [schemes]
        body_auth = body.get("authentication")
        if schemes and isinstance(body_auth, dict):
            provided = body_auth.get("schemes") or []
            if isinstance(provided, str):
                provided = [provided]
            if provided and not any(
                    str(s).lower() in {str(x).lower() for x in schemes}
                    for s in provided):
                return False
    else:
        digest = _credential_digest(str(expected))
    if not digest:
        # 期望凭据为空摘要不等于验签通过（旧版 fail-open）。
        return False
    for candidate in _incoming_credentials(body, auth_header):
        if hmac.compare_digest(_credential_digest(candidate), digest):
            return True
    return False


def check_task_ownership(task_id: str, *,
                         allowed: set[str] | None = None,
                         require_ownership: bool | None = None,
                         env: dict | None = None) -> None:
    """taskId 归属白名单；不满足时抛 A2APushError(403)。

    默认策略：显式要求（env 或参数）时 fail-closed；未要求且没有任何
    白名单来源时保持旧调用方的形状校验兼容。
    """
    if require_ownership is None:
        require_ownership = _env_truthy(REQUIRE_OWNERSHIP_ENV, env)
    if not require_ownership:
        return
    if allowed is None:
        allowed = allowed_task_ids(env=env)
    if not allowed or task_id not in allowed:
        raise A2APushError(
            "push taskId 不在本机已发送 taskId 白名单内，拒绝落账",
            status_code=403)


def _event_id(row: dict) -> str:
    basis = json.dumps(
        {k: row[k] for k in ("kind", "task_id", "context_id", "state",
                             "text", "artifact_id", "final")},
        ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()[:32]


def record_push_event(payload: dict, *,
                      path: Path | str | None = None,
                      allowed_task_ids: set[str] | list[str] | None = None,
                      expected_credentials: dict | str | None = None,
                      auth_header: str = "",
                      require_task_ownership: bool | None = None,
                      env: dict | None = None) -> dict:
    """归一化 + 鉴权/归属校验 + append 账本。重放同事件 duplicate。

    返回行含 event_id/received_at/duplicate。账本写不进去抛
    OSError 让 gateway 回 500——回调方据此重试，而不是以为
    已落账（与 append_event 的不抛口径不同：这里对面是程序，
    明确失败比静默丢事件好）。
    """
    row = normalize_push_event(payload)
    if require_task_ownership is None:
        env_enabled = _env_bool(REQUIRE_OWNERSHIP_ENV, env)
        if env_enabled is not None:
            require_task_ownership = env_enabled
        else:
            require_task_ownership = bool(
                allowed_task_ids) or bool(load_sent_tasks())
    check_task_ownership(
        row["task_id"],
        allowed=set(allowed_task_ids) if allowed_task_ids is not None
        else None,
        require_ownership=require_task_ownership, env=env)
    expected = expected_credentials
    if isinstance(expected_credentials, dict):
        expected = expected_credentials.get(row["task_id"])
    # 登记时无凭据的任务（digest 空）不在此层验签，靠网关层
    # push 专用凭据/角色令牌；登记了凭据就必须对上。
    _has_expected = bool(expected) and not (
        isinstance(expected, dict)
        and not _text(expected.get("credential_sha256")
                      or expected.get("sha256")))
    if _has_expected and not verify_push_authentication(
            payload if isinstance(payload, dict) else {},
            auth_header=auth_header, expected=expected):
        raise A2APushError(
            "push 回调凭据与该 task 登记的 authentication 不一致",
            status_code=401)
    row["event_id"] = _event_id(row)
    target = ledger_path(path)
    # 跨保留段判重（第三十七批）：事件轮转进归档段后重放
    # 仍是 duplicate；只扫现役段会漏判。保留窗口即判重
    # 窗口（超保留数被清理的事件重放会重新落账，模块头
    # 明示）。任一段读不出来抛 OSError 让对面重试，不在
    # 判重不完整时假装新事件落账。
    for line in ROT.read_ledger_lines(target)["lines"]:
        try:
            old = json.loads(line)
        except ValueError:  # noqa: swallow（坏行不挡新事件落账，判重只认能读的行）
            continue
        if isinstance(old, dict) \
                and old.get("event_id") == row["event_id"]:
            return {**old, "duplicate": True}
    row["received_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    info = ROT.append_ledger_line(
        target, json.dumps(row, ensure_ascii=False))
    return {**row, "duplicate": False, "rotation": info}


def read_push_events(*, path: Path | str | None = None,
                     task_id: str = "", limit: int = 100) -> list[dict]:
    """读账本（最近 limit 条，可按 task_id 过滤）。坏行跳过不砖。

    跨轮转保留段读（归档旧→新 + 现役，第三十七批）。
    """
    target = ledger_path(path)
    rows: list[dict] = []
    for line in ROT.read_ledger_lines(target)["lines"]:
        try:
            row = json.loads(line)
        except ValueError:  # noqa: swallow（坏行跳过，读面不因一行坏账全砖）
            continue
        if not isinstance(row, dict):
            continue
        if task_id and row.get("task_id") != task_id:
            continue
        rows.append(row)
    return rows[-max(1, int(limit)):]


def hints_enabled(env: dict | None = None) -> bool:
    """supervisor 轮询互斥提示开关：默认关，显式真值才开。

    关时 supervisor 连账本都不读，巡检行为与接线前逐字节一致。
    """
    raw = (os.environ if env is None else env).get(HINTS_ENV, "")
    return str(raw).strip().lower() in ("1", "true", "on", "yes")


def scan_push_ledger(*, path: Path | str | None = None,
                     scan_limit: int = 2000) -> dict:
    """扫账本尾部 scan_limit 行：有效行/坏行数/是否截断。

    读面共用（控制台投影 + supervisor 提示），一处解析不漂移。
    账本不存在 = 从未收到回调，rows 空、exists False（数过的
    事实）；读不出来（权限/是目录）抛 OSError 由调用方明说，
    不冒充空账本。坏行（非 JSON/非对象/缺 task_id）计数跳过，
    不静默当没发生。rows 按账本顺序（旧→新）。第三十七批起
    跨轮转保留段拼行：total_lines 是保留段内总行数（被清理
    段不覆盖），segments/archive_segments/rotation 随结果
    给出；现役段不存在但有归档段时 exists=True。
    """
    target = ledger_path(path)
    read = ROT.read_ledger_lines(target)
    if not read["exists"]:
        return {"exists": False, "rows": [], "bad_rows": 0,
                "total_lines": 0, "truncated": False,
                "segments": 0, "archive_segments": 0,
                "rotation": ROT.rotation_state(target)}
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
        if not isinstance(row, dict) or not _text(row.get("task_id")):
            bad += 1
            continue
        rows.append(row)
    return {"exists": True, "rows": rows, "bad_rows": bad,
            "total_lines": len(lines),
            "truncated": len(lines) > len(window),
            "segments": read["segments"],
            "archive_segments": read["archive_segments"],
            "rotation": ROT.rotation_state(target)}


def poll_exclusion_hints(*, path: Path | str | None = None,
                         scan_limit: int = 2000) -> list[dict]:
    """轮询互斥提示：最新一条 push 已 final 的 task 清单。

    a2a_delegate 靠 tasks/get 轮询等终态；同一 task 若 push 已
    报 final，继续轮询是重复劳动——但本函数只产提示供
    supervisor 留痕，**不**改推进、不取消轮询（push 可能来自
    别的 client/别的远端，账本分不出来，贸然互斥会误杀）。
    以账本顺序的最新一条为准：final 后又来非 final（任务被
    续跑）则不再提示。按 received_at/task_id 排序稳定输出。
    """
    latest: dict[str, dict] = {}
    for row in scan_push_ledger(path=path, scan_limit=scan_limit)["rows"]:
        latest[_text(row.get("task_id"))] = row
    hints = []
    for task_id, row in latest.items():
        if row.get("final") is not True:
            continue
        hints.append({
            "task_id": task_id,
            "context_id": _text(row.get("context_id")),
            "state": _text(row.get("state")),
            "kind": _text(row.get("kind")),
            "event_id": _text(row.get("event_id")),
            "received_at": _text(row.get("received_at")),
            "hint": "push 已报 final，a2a_delegate 对该 task 的"
                    "轮询与回调重复（仅提示留痕，不改推进）",
        })
    hints.sort(key=lambda h: (h["received_at"], h["task_id"]))
    return hints


__all__ = ["A2APushError", "normalize_push_event", "record_push_event",
           "read_push_events", "ledger_path", "LEDGER_ENV",
           "SENT_TASKS_ENV", "ALLOWED_TASKS_ENV",
           "REQUIRE_OWNERSHIP_ENV", "sent_task_registry_path",
           "load_sent_tasks", "record_sent_task", "allowed_task_ids",
           "verify_push_authentication", "check_task_ownership",
           "HINTS_ENV", "hints_enabled", "scan_push_ledger",
           "poll_exclusion_hints", "MAX_TEXT_CHARS"]
