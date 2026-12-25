#!/usr/bin/env python3
"""Linear Cycle/Document 事件测试（第三十二批）。

钉住的语义：linear_events 合法域扩 cycle/document，默认仍
只开 issue、配置开启才受理（列表 = 开启集合，布尔对象 =
逐类开关缺省保持默认）；Cycle 受理 create 与带 completedAt
的 update，进度类 update 过滤防噪音；Document 只受理
create，编辑 update 过滤；remove/未开启/未知类型过滤返回
None 且 filter_reason 明说；开启后关键字段缺失/类型不对
抛 TriggerError，不编造名称/日期/链接。真 Linear 未联调，
形状按公开文档钉住；gateway 部分真 HTTP 随机端口。
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from agent_stack import limits as LIM                              # noqa: E402
from agent_stack.gateways.external import triggers as TR           # noqa: E402

_ok = 0
_bad: list[str] = []

SECRET_ENV = "TRIG_LINEAR2_TEST_SECRET"
SECRET = "-".join(["linear2", "test", "value"])


def check(name: str, cond, detail: str = "") -> bool:
    global _ok
    if cond:
        _ok += 1
        print(f"  ✓ {name}")
    else:
        _bad.append(name)
        print(f"  ✗ {name}　{detail}")
    return bool(cond)


def _raises(fn) -> bool:
    try:
        fn()
    except TR.TriggerError:
        return True
    return False


def _digest(data: bytes) -> str:
    return hmac.new(SECRET.encode(), data, hashlib.sha256).hexdigest()


def _cfg(**kw) -> TR.TriggerConfig:
    return TR.TriggerConfig(name="ln", kind="webhook",
                            secret_env=SECRET_ENV,
                            signature_scheme="linear", **kw)


def _cycle(**over) -> dict:
    data = {"id": "cycle-uuid-1", "number": 12, "name": "导出治理周",
            "description": "本周期收口导出重试与告警",
            "startsAt": "2026-12-21T00:00:00Z",
            "endsAt": "2026-12-28T00:00:00Z",
            "completedAt": None, "teamId": "team-uuid-1",
            "team": {"id": "team-uuid-1", "key": "ENG",
                     "name": "Engineering"},
            "url": "https://example.invalid/cycle/12",
            "createdAt": "2026-12-21T00:00:00Z",
            "updatedAt": "2026-12-22T03:00:00Z"}
    data.update(over.pop("data", {}))
    payload = {"action": "create", "type": "Cycle", "data": data,
               "webhookTimestamp": int(time.time() * 1000)}
    payload.update(over)
    return payload


def _document(**over) -> dict:
    data = {"id": "doc-uuid-1", "title": "导出链路设计说明",
            "content": "重试分三档，告警走同一口径。",
            "slugId": "export-design", "projectId": "project-uuid-1",
            "project": {"id": "project-uuid-1", "name": "导出链路治理",
                        "url": "https://example.invalid/p/1"},
            "creator": {"name": "dev"},
            "url": "https://example.invalid/doc/1",
            "createdAt": "2026-12-22T03:00:00Z",
            "updatedAt": "2026-12-22T03:00:00Z"}
    data.update(over.pop("data", {}))
    payload = {"action": "create", "type": "Document", "data": data,
               "webhookTimestamp": int(time.time() * 1000)}
    payload.update(over)
    return payload


def _load(rows: list) -> list:
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "triggers.json"
        p.write_text(json.dumps({"triggers": rows}), encoding="utf-8")
        return TR.load_triggers(p)


def unit_checks() -> None:
    print("[A] linear_events 扩域与配置解析")
    check("合法域含 cycle/document、默认仍只开 issue",
          TR.LINEAR_EVENT_TYPES
          == ("issue", "comment", "project", "cycle", "document")
          and _cfg().linear_events == ("issue",))
    loaded = _load([{"name": "ln", "kind": "webhook",
                     "secret_env": SECRET_ENV,
                     "signature_scheme": "linear",
                     "linear_events": {"cycle": True}}])
    check("布尔对象开启 cycle、issue 保持默认开",
          loaded[0].linear_events == ("issue", "cycle"))
    loaded = _load([{"name": "ln", "kind": "webhook",
                     "secret_env": SECRET_ENV,
                     "signature_scheme": "linear",
                     "linear_events": {"document": True,
                                       "issue": False}}])
    check("布尔对象只开 document（关 issue）",
          loaded[0].linear_events == ("document",))
    loaded = _load([{"name": "ln", "kind": "webhook",
                     "secret_env": SECRET_ENV,
                     "signature_scheme": "linear",
                     "linear_events": ["document", "cycle"]}])
    check("列表开启集合原样保留",
          loaded[0].linear_events == ("document", "cycle"))
    check("未知类型配置期拒绝（列表与布尔对象）",
          _raises(lambda: _cfg(linear_events=("issue", "initiative")))
          and _raises(lambda: _load([{
              "name": "ln", "kind": "webhook", "secret_env": SECRET_ENV,
              "signature_scheme": "linear",
              "linear_events": {"initiative": True}}])))
    check("重复声明配置期拒绝",
          _raises(lambda: _cfg(linear_events=("cycle", "cycle"))))
    check("非 linear 源声明 cycle/document 拒绝假装生效",
          _raises(lambda: TR.TriggerConfig(
              name="gh", kind="webhook", secret_env=SECRET_ENV,
              signature_scheme="github",
              linear_events=("issue", "cycle"))))

    print("[B] Linear Cycle")
    ln = _cfg()
    check("Cycle 默认过滤（未开启）且明说",
          TR.normalize(ln, _cycle()) is None
          and "linear_events" in TR.filter_reason(ln, _cycle()))
    check("未开启时坏形状也只过滤不报错",
          TR.normalize(ln, _cycle(data={"id": "c1"})) is None)
    ln_c = _cfg(linear_events=("issue", "cycle"))
    req = TR.normalize(ln_c, _cycle())
    check("开启后 create 受理：编号/名称/周期/团队/url 映射",
          req is not None and "Cycle 12：导出治理周" in req.goal
          and "2026-12-21" in req.goal and "2026-12-28" in req.goal
          and "ENG" in req.goal
          and req.reply_to == "https://example.invalid/cycle/12"
          and req.meta["type"] == "Cycle"
          and req.meta["number"] == 12
          and req.meta["team"] == "ENG", f"{req}")
    check("Cycle 幂等键 = data.id+action+updatedAt",
          req.request_id
          == "trigger:ln:cycle-uuid-1:create:2026-12-22T03:00:00Z")
    req = TR.normalize(ln_c, _cycle(data={"number": None}))
    check("只有 name（无编号）受理、不编造编号",
          req is not None and "Cycle：导出治理周" in req.goal
          and req.meta["number"] is None)
    req = TR.normalize(ln_c, _cycle(data={"name": None, "number": 7}))
    check("只有 number（未命名周期）受理、不编造名称",
          req is not None and "Cycle 7" in req.goal
          and req.meta["name"] == "")
    progress = _cycle(action="update")
    check("进度类 update 过滤且明说未完成",
          TR.normalize(ln_c, progress) is None
          and "未完成" in TR.filter_reason(ln_c, progress))
    done = _cycle(action="update",
                  data={"completedAt": "2026-12-28T10:00:00Z",
                        "updatedAt": "2026-12-28T10:00:00Z"})
    req = TR.normalize(ln_c, done)
    check("已完成 update 受理：完成时间进正文/meta",
          req is not None and "已完成：2026-12-28" in req.goal
          and req.meta["completed_at"] == "2026-12-28T10:00:00Z"
          and TR.filter_reason(ln_c, done) == "", f"{req}")
    check("Cycle remove 过滤",
          TR.normalize(ln_c, _cycle(action="remove")) is None
          and "remove" in TR.filter_reason(
              ln_c, _cycle(action="remove")))
    check("开启后缺 startsAt/endsAt 拒绝（形状从严）",
          _raises(lambda: TR.normalize(
              ln_c, _cycle(data={"startsAt": None})))
          and _raises(lambda: TR.normalize(
              ln_c, _cycle(data={"endsAt": ""}))))
    check("name 与 number 都没有拒绝（拼不出标题）",
          _raises(lambda: TR.normalize(
              ln_c, _cycle(data={"name": None, "number": None}))))
    check("number 非正整数拒绝（布尔/字符串/零）",
          _raises(lambda: TR.normalize(
              ln_c, _cycle(data={"number": True})))
          and _raises(lambda: TR.normalize(
              ln_c, _cycle(data={"number": "12"})))
          and _raises(lambda: TR.normalize(
              ln_c, _cycle(data={"number": 0}))))
    check("startsAt 非字符串拒绝",
          _raises(lambda: TR.normalize(
              ln_c, _cycle(data={"startsAt": 1766275200}))))
    check("team 非对象/description 非字符串拒绝",
          _raises(lambda: TR.normalize(
              ln_c, _cycle(data={"team": "ENG"})))
          and _raises(lambda: TR.normalize(
              ln_c, _cycle(data={"description": ["x"]}))))

    print("[C] Linear Document")
    check("Document 默认过滤（未开启）且明说",
          TR.normalize(ln, _document()) is None
          and "linear_events" in TR.filter_reason(ln, _document()))
    ln_d = _cfg(linear_events=("issue", "document"))
    req = TR.normalize(ln_d, _document())
    check("开启后 create 受理：标题/正文/项目/作者/url 映射",
          req is not None and "导出链路设计说明" in req.goal
          and "重试分三档" in req.goal
          and "所属项目：导出链路治理" in req.goal
          and req.reply_to == "https://example.invalid/doc/1"
          and req.meta["type"] == "Document"
          and req.meta["project_id"] == "project-uuid-1"
          and req.meta["creator"] == "dev"
          and req.meta["slug_id"] == "export-design", f"{req}")
    check("Document 幂等键投递 id 优先",
          TR.normalize(ln_d, {**_document(),
                              "delivery_id": "ln-del-9"}).request_id
          == "trigger:ln:ln-del-9")
    req = TR.normalize(ln_d, _document(
        data={"url": None, "content": None, "project": None,
              "projectId": None, "creator": None}))
    check("无正文/项目/链接仍受理、不编造",
          req is not None and "导出链路设计说明" in req.goal
          and req.reply_to == "" and req.meta["project"] == ""
          and req.meta["creator"] == "")
    req = TR.normalize(ln_d, _document(data={"url": None}))
    check("文档无 url 时 reply_to 回退项目 url",
          req is not None
          and req.reply_to == "https://example.invalid/p/1")
    check("Document update 过滤（编辑不是新任务）且明说",
          TR.normalize(ln_d, _document(action="update")) is None
          and "update" in TR.filter_reason(
              ln_d, _document(action="update")))
    check("Document remove 过滤",
          TR.normalize(ln_d, _document(action="remove")) is None)
    check("开启后缺 title/id 拒绝（形状从严）",
          _raises(lambda: TR.normalize(
              ln_d, _document(data={"title": ""})))
          and _raises(lambda: TR.normalize(
              ln_d, _document(data={"id": ""}))))
    check("title/content 非字符串拒绝",
          _raises(lambda: TR.normalize(
              ln_d, _document(data={"title": 42})))
          and _raises(lambda: TR.normalize(
              ln_d, _document(data={"content": {"blocks": []}}))))
    check("project 非对象拒绝",
          _raises(lambda: TR.normalize(
              ln_d, _document(data={"project": "导出链路治理"}))))
    only_doc = _cfg(linear_events=("document",))
    issue = {"action": "create", "type": "Issue",
             "data": {"id": "i1", "title": "修复登录超时",
                      "updatedAt": "2026-12-22T03:00:00Z"},
             "webhookTimestamp": int(time.time() * 1000)}
    check("只开 document 时 Issue 过滤（开关统一管辖）",
          TR.normalize(only_doc, issue) is None
          and "linear_events" in TR.filter_reason(only_doc, issue))
    check("未知类型（Initiative）过滤不报错",
          TR.normalize(ln_d, _document(type="Initiative")) is None
          and "Initiative" in TR.filter_reason(
              ln_d, _document(type="Initiative")))


def _load_gateway():
    spec = importlib.util.spec_from_file_location(
        "agent_gateway_linear2", ROOT / "scripts" / "agent-gateway.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _call(url, *, payload, extra):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Accept": "application/json",
               "Content-Type": "application/json",
               "Authorization": "Bearer tkn", **extra}
    req = urllib.request.Request(url, data=data, headers=headers,
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return int(resp.status), json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return int(exc.code), json.loads(raw)
        except ValueError:
            return int(exc.code), {}


def gateway_checks() -> None:
    print("[D] gateway Cycle/Document（真 HTTP，验签后归一化）")
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = Path(raw_tmp)
        os.environ["AGENT_STACK_HOME"] = str(tmp / "home")
        os.environ["AGENT_STACK_TOPICS"] = str(tmp / "topics")
        os.environ["AGENT_STACK_EXTERNAL_SUBMIT"] = "1"
        os.environ[SECRET_ENV] = SECRET
        LIM.LIMITS_FILE = tmp / "limits.json"
        LIM.AUDIT_LOG = tmp / "limits-audit.jsonl"
        for attr in ("LIFE_CFG", "HERMES_CFG", "HERMES_LIFE",
                     "HERMES_WORKER", "HERMES_MANAGER"):
            setattr(LIM, attr, tmp / f"{attr}.absent")
        LIM.LIMITS_FILE.write_text(json.dumps(
            {"external": {}, "unit": {"intake_cutover": True},
             "__pad": "x" * 64}), encoding="utf-8")
        cfg_path = tmp / "triggers.json"
        cfg_path.write_text(json.dumps({"triggers": [
            {"name": "linear-hook", "kind": "webhook",
             "secret_env": SECRET_ENV, "signature_scheme": "linear"},
            {"name": "linear-docs", "kind": "webhook",
             "secret_env": SECRET_ENV, "signature_scheme": "linear",
             "linear_events": {"cycle": True, "document": True}},
        ]}), encoding="utf-8")
        gw = _load_gateway()
        server = gw.create_server("127.0.0.1", 0, "tkn", verbose=False,
                                  triggers_config=str(cfg_path))
        url = f"http://127.0.0.1:{server.server_address[1]}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            payload = _cycle()
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body = _call(
                url + "/v1/triggers/linear-hook", payload=payload,
                extra={"Linear-Signature": _digest(raw)})
            check("linear Cycle 未开启过滤 202 且 note 明说",
                  code == 202 and body.get("filtered")
                  and "linear_events" in str(body.get("note")),
                  f"{code} {body}")
            payload = _document()
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body = _call(
                url + "/v1/triggers/linear-docs", payload=payload,
                extra={"Linear-Signature": _digest(raw),
                       "Linear-Delivery": "ln-del-doc"})
            check("linear Document 开启后受理 200，幂等键=投递 id",
                  code == 200 and body.get("ok")
                  and body.get("request_id")
                  == "trigger:linear-docs:ln-del-doc",
                  f"{code} {body}")
            payload = _cycle(action="update")
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body = _call(
                url + "/v1/triggers/linear-docs", payload=payload,
                extra={"Linear-Signature": _digest(raw)})
            check("linear Cycle 进度 update 过滤 202 且 note 明说",
                  code == 202 and body.get("filtered")
                  and "未完成" in str(body.get("note")),
                  f"{code} {body}")
            payload = _cycle(
                action="update",
                data={"completedAt": "2026-12-28T10:00:00Z",
                      "updatedAt": "2026-12-28T10:00:00Z"})
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            code, body = _call(
                url + "/v1/triggers/linear-docs", payload=payload,
                extra={"Linear-Signature": _digest(raw),
                       "Linear-Delivery": "ln-del-cycle-done"})
            check("linear Cycle 已完成 update 受理 200 带幂等键",
                  code == 200 and body.get("ok")
                  and body.get("request_id")
                  == "trigger:linear-docs:ln-del-cycle-done",
                  f"{code} {body}")
        finally:
            server.shutdown()
            server.server_close()


def main() -> int:
    unit_checks()
    gateway_checks()
    print(f"\n{_ok} 通过 / {len(_bad)} 失败")
    if _bad:
        print("失败：", "、".join(_bad))
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
